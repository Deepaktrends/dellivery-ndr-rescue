"""Stateful multilingual NDR conversation agent (V3.2 — final hardened).

Combines:
- Deterministic STOP override (overrides all states & brand configs)
- Local PII redaction & local address/PIN extraction
- Deterministic confirmation & RTO family-member disambiguation
- Brand-level allowed_actions enforcement (cannot disable mandatory safety rules)
- IST scheduling validation (today..+3, no Sundays) + stale-date revalidation at confirmation
- Fail-closed pincode serviceability + trusted-city verification
- Honest TMS response formatting (never claims "Done!" before TMS confirms write-back)
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
import re
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from backend.gemini_gateway import (
    ConversationState,
    CustomerIntent,
    GeminiAnalysis,
    GeminiGateway,
    Intent,
    Language,
    PendingAction,
    PendingConfirmation,
    ReasonCode,
)
from backend.pii_redactor import (
    OptOutSignal,
    detect_language_hint,
    detect_opt_out_signal,
    extract_address_candidate_locally,
    redact_for_llm,
)

IST = ZoneInfo("Asia/Kolkata")

_VALID_PHASES = {"initial", "active", "awaiting_confirmation", "awaiting_address", "awaiting_slot"}
_VALID_LANGS = {"en", "hinglish", "hi", "ta"}
_VALID_PENDING_ACTIONS = {"reattempt", "address_update", "prepaid", "rto"}
_VALID_PENDING_QUESTIONS = {"none", "order_family", "action_confirmation"}
_VALID_SLOTS = {"morning", "afternoon", "evening"}
_ALL_BUSINESS_ACTIONS = frozenset({"reattempt", "address_update", "prepaid", "rto"})


def _opt_str(val: Any) -> str | None:
    if isinstance(val, str):
        s = val.strip()
        return s if s else None
    return None


def _normalize_allowed_actions(allowed_actions: Iterable[str] | None) -> frozenset[str]:
    if allowed_actions is None:
        return _ALL_BUSINESS_ACTIONS
    cleaned = {
        a.strip().lower()
        for a in allowed_actions
        if isinstance(a, str) and a.strip().lower() in _ALL_BUSINESS_ACTIONS
    }
    return frozenset(cleaned)


# ---------------------------------------------------------
# Deterministic Confirmation & Family-Member Disambiguation
# ---------------------------------------------------------
_FAMILY_NOUN_RE = re.compile(
    r"(?i)"
    r"\b(?:brother|sister|mom|mum|mother|dad|father|wife|husband|spouse|son|daughter|"
    r"parents?|family|relative|cousin|roommate|bhai|bhaiya|behen|didi|papa|mummy|maa|"
    r"pati|patni|beta|beti|ghar\s*wale|parivar)\b"
    r"|भाई|बहन|पापा|मम्मी|माँ|पिता|पत्नी|पति|परिवार|घर\s*वाले"
    r"|அண்ணன்|தம்பி|அக்கா|தங்கை|அப்பா|அம்மா|மனைவி|கணவர்|குடும்ப",
)

_FAMILY_NEGATION_RE = re.compile(
    r"(?i)"
    r"\b(?:nobody|no\s*one|none|neither|didn'?t|did\s+not|never|not\s+ordered|"
    r"koi\s+nahi|kisi\s+ne\s+nahi|nahi\s+kiya)\b"
    r"|किसी\s+ने\s+नहीं|कोई\s+नहीं|नहीं\s+किया"
    r"|யாரும்\s+இல்லை|செய்யவில்லை",
)

_AFFIRMATIVE_RE = re.compile(
    r"(?i)"
    r"(?:\b(?:yes|yeah|yep|yup|correct|confirm|confirmed|ok|okay|sure|proceed|go\s+ahead|"
    r"right|haan|han|ha|sahi|theek|thik|bilkul|kar\s*do|kardo)\b)"
    r"|(?:हाँ|हां|सही|ठीक|बिल्कुल|पुष्टि)"
    r"|(?:ஆம்|சரி|உறுதி)",
)

_NEGATIVE_RE = re.compile(
    r"(?i)"
    r"(?:\b(?:no|nope|nah|wrong|don'?t|do\s+not|nahi|nhi|mat|galat|never\s+mind)\b)"
    r"|(?:नहीं|गलत|मत)"
    r"|(?:இல்லை|வேண்டாம்|தவறு)",
)


def detect_family_order_claim(text: str) -> bool:
    """
    Returns True ONLY when the customer affirmatively claims a family member
    placed the order (e.g., "Yes, my brother ordered it"), and False when they
    negate it (e.g., "Yes, correct. Nobody in my family ordered it.").
    """
    if not isinstance(text, str) or not text.strip():
        return False
    if not _FAMILY_NOUN_RE.search(text):
        return False
    if _FAMILY_NEGATION_RE.search(text):
        return False
    return True


def detect_explicit_confirmation(text: str) -> Literal["yes", "no", "unclear"]:
    """
    Deterministic check for customer confirmation in en, hinglish, hi, ta.
    Blocks false positives when affirmative & negative signals conflict.
    """
    if not isinstance(text, str) or not text.strip():
        return "unclear"
    has_yes = bool(_AFFIRMATIVE_RE.search(text))
    has_no = bool(_NEGATIVE_RE.search(text))

    # Special case: "Yes, correct. Nobody in my family ordered it." has "Yes/correct"
    # and "nobody" (not matched by _NEGATIVE_RE), so it cleanly resolves to "yes".
    if has_yes and not has_no:
        return "yes"
    if has_no and not has_yes:
        return "no"
    return "unclear"


# ---------------------------------------------------------
# Multi-Turn State & Result Models
# ---------------------------------------------------------
@dataclass
class AgentState:
    """Validated JSON-serializable multi-turn state stored in Conversation.pending_action."""
    phase: str = "initial"
    language: str = "en"
    pending_action: str | None = None
    pending_question: str = "none"
    prior_intent: str | None = None

    # Accumulated multi-turn delivery slots (kept local, never sent to Gemini)
    collected_line1: str | None = None
    collected_landmark: str | None = None
    collected_pincode: str | None = None
    collected_day_offset: int | None = None
    collected_slot: str | None = None
    resolved_date_ist: str | None = None
    rto_reason: str | None = None

    def clear_pending(self) -> None:
        self.pending_action = None
        self.pending_question = "none"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, default_lang: str = "en") -> "AgentState":
        safe_default_lang = default_lang if default_lang in _VALID_LANGS else "en"
        if not isinstance(data, dict):
            return cls(language=safe_default_lang)

        phase = data.get("phase")
        if phase not in _VALID_PHASES:
            phase = "active"

        lang = data.get("language")
        if lang not in _VALID_LANGS:
            lang = safe_default_lang

        pending_action = data.get("pending_action")
        if pending_action not in _VALID_PENDING_ACTIONS:
            pending_action = None

        pending_question = data.get("pending_question")
        if pending_question not in _VALID_PENDING_QUESTIONS:
            pending_question = "none"
        if pending_action is None and pending_question == "action_confirmation":
            pending_question = "none"

        prior_intent = _opt_str(data.get("prior_intent"))
        if prior_intent not in {i.value for i in Intent}:
            prior_intent = None

        raw_offset = data.get("collected_day_offset")
        day_offset = (
            raw_offset
            if isinstance(raw_offset, int) and not isinstance(raw_offset, bool) and 0 <= raw_offset <= 3
            else None
        )

        slot = data.get("collected_slot")
        if slot not in _VALID_SLOTS:
            slot = None

        return cls(
            phase=phase,
            language=lang,
            pending_action=pending_action,
            pending_question=pending_question,
            prior_intent=prior_intent,
            collected_line1=_opt_str(data.get("collected_line1")),
            collected_landmark=_opt_str(data.get("collected_landmark")),
            collected_pincode=_opt_str(data.get("collected_pincode")),
            collected_day_offset=day_offset,
            collected_slot=slot,
            resolved_date_ist=_opt_str(data.get("resolved_date_ist")),
            rto_reason=_opt_str(data.get("rto_reason")),
        )

    def to_gateway_state(self) -> ConversationState:
        return ConversationState(
            phase=self.phase if self.phase in _VALID_PHASES else "active",
            pending_action=PendingAction(self.pending_action) if self.pending_action in _VALID_PENDING_ACTIONS else None,
            prior_intent=Intent(self.prior_intent) if self.prior_intent in {i.value for i in Intent} else None,
            pending_question=self.pending_question if self.pending_question in _VALID_PENDING_QUESTIONS else "none",
        )


@dataclass(frozen=True)
class AgentTurnResult:
    reply_text: str
    new_status: str  # ACTIVE | AWAITING_CONFIRMATION | HUMAN_REQUESTED | RESOLVED | CLOSED_RTO | CLOSED_ABUSIVE | OPTED_OUT | CLOSED_NO_REPLY
    state: AgentState
    redacted_text: str
    tms_action: str | None = None  # reattempt | address_update | prepaid | rto | opt_out
    tms_payload: dict[str, Any] | None = None
    requires_tms_confirmation: bool = False  # True => orchestrator MUST call format_tms_result_message() after TMS write
    outcome: str | None = None
    decision_trace: dict[str, Any] = field(default_factory=dict)
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_inr: Any = None


# ---------------------------------------------------------
# IST Date & Sunday Validation (today .. today+3, no Sundays)
# ---------------------------------------------------------
def resolve_ist_reattempt_date(day_offset: int, now_ist: datetime | None = None) -> tuple[str | None, str | None]:
    """
    Validate day_offset (0..3) in IST and reject Sundays.
    Returns (YYYY-MM-DD, None) if valid, or (None, error_code) if invalid/Sunday.
    """
    if isinstance(day_offset, bool) or not isinstance(day_offset, int) or day_offset < 0 or day_offset > 3:
        return None, "OUT_OF_RANGE"
    base = now_ist.astimezone(IST) if now_ist else datetime.now(IST)
    target = (base + timedelta(days=day_offset)).date()
    if target.weekday() == 6:  # Sunday
        return None, "SUNDAY_NOT_ALLOWED"
    return target.isoformat(), None


def validate_stored_ist_date(date_iso: str | None, now_ist: datetime | None = None) -> tuple[bool, str | None]:
    """
    Re-validate a previously stored YYYY-MM-DD date at confirmation time so a date
    picked before midnight IST (or corrupted in DB) can never be booked if stale.
    """
    if not date_iso or not isinstance(date_iso, str):
        return False, "OUT_OF_RANGE"
    try:
        target = date.fromisoformat(date_iso)
    except ValueError:
        return False, "OUT_OF_RANGE"

    base_today = (now_ist.astimezone(IST) if now_ist else datetime.now(IST)).date()
    if target.weekday() == 6:
        return False, "SUNDAY_NOT_ALLOWED"
    if target < base_today or target > base_today + timedelta(days=3):
        return False, "OUT_OF_RANGE"
    return True, None


# ---------------------------------------------------------
# Multilingual Response Templates (en, hinglish, hi, ta)
# ---------------------------------------------------------
_OPENING_TEMPLATES: dict[str, dict[str, str]] = {
    "CUSTOMER_NOT_REACHABLE": {
        "en": "Hi! We missed you for your {brand} COD delivery (AWB {awb}). Would you like to schedule a re-attempt (today to +3 days, Mon–Sat: morning/afternoon/evening)?",
        "hinglish": "Namaste! Aapka {brand} COD order (AWB {awb}) deliver nahi ho paya kyunki aap unreachable the. Kya aap naya delivery din aur slot (morning/afternoon/evening, Mon–Sat) batayenge?",
        "hi": "नमस्ते! आपका {brand} COD ऑर्डर (AWB {awb}) डिलीवर नहीं हो पाया। कृपया नया दिन (आज से 3 दिन के भीतर, रविवार छोड़कर) और स्लॉट (सुबह/दोपहर/शाम) बताएं।",
        "ta": "வணக்கம்! உங்கள் {brand} COD ஆர்டர் (AWB {awb}) வழங்க முடியவில்லை. மீண்டும் டெலிவரி செய்ய நாள் மற்றும் நேரம் (காலை/மதியம்/மாலை, ஞாயிறு தவிர) தெரிவிக்கவும்.",
    },
    "ADDRESS_ISSUE": {
        "en": "Hi! Our courier had trouble finding the address for your {brand} order (AWB {awb}). Please share your house/flat number, nearby landmark, and 6-digit PIN code.",
        "hinglish": "Namaste! Aapke {brand} order (AWB {awb}) ka address mil nahi paya. Kripya house/flat number, landmark aur 6-digit pincode bhejein.",
        "hi": "नमस्ते! आपके {brand} ऑर्डर (AWB {awb}) का पता सही नहीं मिला। कृपया घर/फ्लैट नंबर, लैंडमार्क और 6 अंकों का पिनकोड भेजें।",
        "ta": "வணக்கம்! உங்கள் {brand} ஆர்டர் (AWB {awb}) முகவரி சரியாக கிடைக்கவில்லை. வீட்டு/பிளாட் எண், அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடு அனுப்பவும்.",
    },
    "FUTURE_DELIVERY_REQUESTED": {
        "en": "Hi! You requested a later delivery for your {brand} order (AWB {awb}). Please share your preferred day (today to +3 days, Mon–Sat) and slot (morning/afternoon/evening).",
        "hinglish": "Namaste! Aapne {brand} order (AWB {awb}) baad mein deliver karne ko kaha tha. Kripya pasandida din (aaj se +3 din, Mon–Sat) aur slot (morning/afternoon/evening) batayein.",
        "hi": "नमस्ते! आपने {brand} ऑर्डर (AWB {awb}) बाद में डिलीवर करने का अनुरोध किया था। कृपया दिन (रविवार छोड़कर) और स्लॉट (सुबह/दोपहर/शाम) बताएं।",
        "ta": "வணக்கம்! உங்கள் {brand} ஆர்டர் (AWB {awb}) பின்னர் வழங்க கேட்டுள்ளீர்கள். விரும்பிய நாள் (ஞாயிறு தவிர) மற்றும் நேரம் (காலை/மதியம்/மாலை) தெரிவிக்கவும்.",
    },
    "CUSTOMER_REFUSED": {
        "en": "Hi! Delivery of your {brand} order (AWB {awb}) was marked refused. In case a family member placed it, please let us know—otherwise reply to confirm returning it (RTO).",
        "hinglish": "Namaste! Aapka {brand} order (AWB {awb}) refuse mark hua hai. Agar parivar ke kisi member ne order kiya ho toh batayein—warna return (RTO) ke liye reply karein.",
        "hi": "नमस्ते! आपका {brand} ऑर्डर (AWB {awb}) अस्वीकार चिह्नित है। यदि परिवार के किसी सदस्य ने ऑर्डर किया हो तो बताएं, अन्यथा रिटर्न (RTO) के लिए उत्तर दें।",
        "ta": "வணக்கம்! உங்கள் {brand} ஆர்டர் (AWB {awb}) மறுக்கப்பட்டதாக பதிவாகியுள்ளது. குடும்ப உறுப்பினர் ஆர்டர் செய்திருந்தால் தெரிவிக்கவும், இல்லையெனில் திரும்ப அனுப்ப (RTO) பதில் அளிக்கவும்.",
    },
    "COD_NOT_READY": {
        "en": "Hi! Your {brand} COD order (AWB {awb}) could not be delivered as cash wasn't ready. Would you like to switch to online prepaid payment or schedule a re-attempt?",
        "hinglish": "Namaste! Cash ready na hone ke karan aapka {brand} COD order (AWB {awb}) deliver nahi ho paya. Kya aap online prepaid karna chahenge ya re-attempt schedule karein?",
        "hi": "नमस्ते! नकद तैयार न होने के कारण आपका {brand} COD ऑर्डर (AWB {awb}) डिलीवर नहीं हो पाया। क्या आप ऑनलाइन प्रीपेड भुगतान करना चाहेंगे या नया डिलीवरी स्लॉट बुक करें?",
        "ta": "வணக்கம்! பணம் தயாராக இல்லாததால் உங்கள் {brand} COD ஆர்டர் (AWB {awb}) வழங்க முடியவில்லை. ஆன்லைனில் செலுத்த (Prepaid) விரும்புகிறீர்களா அல்லது மறு-டெலிவரி நேரம் குறிக்கலாமா?",
    },
}

_MESSAGES: dict[str, dict[str, str]] = {
    "opt_out": {
        "en": "You have been opted out. We will not send any further messages about this delivery.",
        "hinglish": "Aapko opt-out kar diya gaya hai. Ab is delivery ke baare mein koi aur message nahi aayega.",
        "hi": "आपको ऑप्ट-आउट कर दिया गया है। इस डिलीवरी के बारे में अब कोई संदेश नहीं भेजा जाएगा।",
        "ta": "நீங்கள் செய்திகளிலிருந்து விலக்கப்பட்டுள்ளீர்கள். இனி இந்த டெலிவரி குறித்து எந்த செய்தியும் அனுப்பப்படாது.",
    },
    "close_politely": {
        "en": "We're sorry for the inconvenience. We'll close this chat now—if you need help later, please reach our operations support desk.",
        "hinglish": "Asuvidha ke liye maafi chahte hain. Hum ye chat band kar rahe hain—zaroorat ho toh aap hamari ops support team se sampark kar sakte hain.",
        "hi": "असुविधा के लिए खेद है। हम यह चैट बंद कर रहे हैं—सहायता के लिए आप हमारी ऑप्स सपोर्ट टीम से संपर्क कर सकते हैं।",
        "ta": "சிரமத்திற்கு வருந்துகிறோம். இந்த உரையாடலை முடிக்கிறோம்—உதவி தேவைப்பட்டால் எங்கள் ஆதரவு குழுவை தொடர்பு கொள்ளலாம்.",
    },
    "no_promise": {
        "en": "I'm unable to offer discounts, refunds, or free delivery. However, I can schedule a re-attempt or arrange a return (RTO)—which would you prefer?",
        "hinglish": "Main discount, refund ya free delivery ka vaada nahi kar sakta. Lekin main re-attempt schedule ya return (RTO) karwa sakta hoon—aap kya chahenge?",
        "hi": "मैं छूट, रिफंड या मुफ्त डिलीवरी का वादा नहीं कर सकता। हालांकि, मैं दोबारा डिलीवरी या रिटर्न (RTO) की व्यवस्था कर सकता हूँ—आप क्या चाहेंगे?",
        "ta": "தள்ளுபடி, பணம் திரும்பப் பெறுதல் அல்லது இலவச டெலிவரி வழங்க முடியாது. ஆனால் மறு-டெலிவரி அல்லது திரும்ப அனுப்புதல் (RTO) ஏற்பாடு செய்யலாம்—எதை விரும்புகிறீர்கள்?",
    },
    "redirect": {
        "en": "I can only help with your pending delivery. Would you like to reschedule, update your address, switch to prepaid, or return the order?",
        "hinglish": "Main sirf aapki delivery mein madad kar sakta hoon. Kya aap re-attempt, address update, prepaid ya return karna chahenge?",
        "hi": "मैं केवल आपकी डिलीवरी में सहायता कर सकता हूँ। क्या आप दोबारा डिलीवरी, पता अपडेट, प्रीपेड या रिटर्न करना चाहेंगे?",
        "ta": "உங்கள் டெலிவரி தொடர்பான உதவி மட்டுமே என்னால் செய்ய முடியும். மறு-டெலிவரி, முகவரி மாற்றம், ஆன்லைன் கட்டணம் அல்லது திரும்ப அனுப்ப வேண்டுமா?",
    },
    "action_not_allowed": {
        "en": "That option isn't enabled for this brand. Available options: {options}. Please let me know how you'd like to proceed.",
        "hinglish": "Is brand ke liye ye option uplabdh nahi hai. Uplabdh options: {options}. Kripya batayein aap kaise aage badhna chahenge.",
        "hi": "इस ब्रांड के लिए यह विकल्प उपलब्ध नहीं है। उपलब्ध विकल्प: {options}। कृपया बताएं आप कैसे आगे बढ़ना चाहेंगे।",
        "ta": "இந்த பிராண்டிற்கு அந்த விருப்பம் இல்லை. கிடைக்கும் விருப்பங்கள்: {options}. எவ்வாறு தொடர விரும்புகிறீர்கள்?",
    },
    "human_handoff": {
        "en": "Your request for a human support agent has been recorded. Automation is paused—please wait for an operator to join.",
        "hinglish": "Human support agent ke liye aapka request note kar liya gaya hai. Automation rok diya gaya hai—kripya operator ke judne ka intezaar karein.",
        "hi": "सपोर्ट एजेंट के लिए आपका अनुरोध दर्ज कर लिया गया है। ऑटोमेशन रोक दिया गया है—कृपया ऑपरेटर के जुड़ने की प्रतीक्षा करें।",
        "ta": "மனித ஆதரவு முகவருக்கான உங்கள் கோரிக்கை பதிவு செய்யப்பட்டது. தானியங்கி பதில்கள் நிறுத்தப்பட்டுள்ளன—தயவுசெய்து காத்திருக்கவும்.",
    },
    "reminder": {
        "en": "Quick reminder: please reply with your preferred delivery slot, corrected address, or say cancel/STOP so we can update your shipment.",
        "hinglish": "Reminder: kripya apna delivery slot, sahi address, ya cancel/STOP batayein taaki hum aapka order update kar sakein.",
        "hi": "अनुस्मारक: कृपया अपना पसंदीदा डिलीवरी स्लॉट, सही पता या रद्द करने के लिए उत्तर दें।",
        "ta": "நினைவூட்டல்: உங்கள் டெலிவரி நேரம், சரியான முகவரி அல்லது ரத்து செய்ய விரும்பினால் பதில் அளிக்கவும்.",
    },
    "confirm_rto": {
        "en": "Just in case a family member placed this order, you may want to check with them. Otherwise, please reply 'Yes' to confirm cancelling and returning this shipment (RTO).",
        "hinglish": "Ho sakta hai parivar ke kisi member ne ye order kiya ho—agar aisa hai toh batayein. Warna order cancel/return (RTO) confirm karne ke liye 'Haan' likhein.",
        "hi": "हो सकता है परिवार के किसी सदस्य ने यह ऑर्डर किया हो—यदि ऐसा है तो बताएं। अन्यथा ऑर्डर वापस (RTO) करने की पुष्टि के लिए 'हाँ' लिखें।",
        "ta": "குடும்ப உறுப்பினர் யாராவது இந்த ஆர்டரை செய்திருக்கலாம்—அவ்வாறெனில் தெரிவிக்கவும். இல்லையெனில், ஆர்டரை ரத்து செய்து திரும்ப அனுப்ப (RTO) 'ஆம்' என உறுதிப்படுத்தவும்.",
    },
    "confirm_prepaid": {
        "en": "Please confirm (Yes) to switch your COD order to online prepaid payment, and we will send your payment link.",
        "hinglish": "Apne COD order ko online prepaid mein badalne ke liye 'Haan' likh kar confirm karein, hum payment link bhej denge.",
        "hi": "अपने COD ऑर्डर को ऑनलाइन प्रीपेड में बदलने की पुष्टि के लिए 'हाँ' लिखें, हम भुगतान लिंक भेज देंगे।",
        "ta": "உங்கள் COD ஆர்டரை ஆன்லைன் கட்டணமாக (Prepaid) மாற்ற 'ஆம்' என உறுதிப்படுத்தவும், கட்டண இணைப்பு அனுப்பப்படும்.",
    },
    "ask_clear_confirmation": {
        "en": "Please reply clearly with 'Yes' to confirm or 'No' to cancel this change.",
        "hinglish": "Kripya confirm karne ke liye 'Haan' ya cancel karne ke liye 'Nahi' likhein.",
        "hi": "कृपया पुष्टि के लिए 'हाँ' या रद्द करने के लिए 'नहीं' लिखें।",
        "ta": "உறுதிப்படுத்த 'ஆம்' அல்லது ரத்து செய்ய 'இல்லை' எனத் தெளிவாகப் பதிலளிக்கவும்.",
    },
    "invalid_pincode": {
        "en": "The PIN code '{pin}' is invalid or unserviceable. Please share a valid 6-digit Indian PIN code.",
        "hinglish": "PIN code '{pin}' galat ya unserviceable hai. Kripya sahi 6-digit Indian PIN code bhejein.",
        "hi": "पिनकोड '{pin}' अमान्य या असर्विसेबल है। कृपया सही 6 अंकों का पिनकोड भेजें।",
        "ta": "பின்கோடு '{pin}' தவறானது அல்லது சேவைக்கு உட்படாதது. தயவுசெய்து சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "pincode_city_mismatch": {
        "en": "PIN code '{pin}' belongs to {pin_city}, which differs from your shipment city ({city}). Please confirm a valid PIN in {city}, or let us know if you need ops support.",
        "hinglish": "PIN code '{pin}' {pin_city} ka hai, jo aapke shipment city ({city}) se alag hai. Kripya {city} ka sahi PIN bhejein ya ops support maangein.",
        "hi": "पिनकोड '{pin}' {pin_city} का है, जो आपके शिपमेंट शहर ({city}) से अलग है। कृपया {city} का सही पिनकोड भेजें।",
        "ta": "பின்கோடு '{pin}' {pin_city} நகரத்திற்கு உரியது, உங்கள் ஆர்டர் நகரம் ({city}) வேறு. {city} பின்கோடை அனுப்பவும்.",
    },
    "pincode_check_unavailable": {
        "en": "We couldn't verify PIN code serviceability right now. I've flagged this for our ops team to update your address safely.",
        "hinglish": "Abhi PIN code serviceability verify nahi ho pa rahi hai. Maine aapka request ops team ko bhej diya hai.",
        "hi": "अभी पिनकोड सत्यापित नहीं हो सका। सुरक्षित अपडेट के लिए मैंने इसे हमारी ऑप्स टीम को भेज दिया है।",
        "ta": "இப்போது பின்கோடை சரிபார்க்க முடியவில்லை. உங்கள் முகவரியை பாதுகாப்பாக புதுப்பிக்க எங்கள் குழுவிற்கு அனுப்பியுள்ளோம்.",
    },
    "sunday_blocked": {
        "en": "Deliveries are not scheduled on Sundays. Please pick another day (today to +3 days, Mon–Sat) and slot (morning/afternoon/evening).",
        "hinglish": "Sunday ko delivery schedule nahi hoti. Kripya Monday–Saturday mein koi aur din (aaj se +3 din) aur slot batayein.",
        "hi": "रविवार को डिलीवरी नहीं होती। कृपया सोमवार से शनिवार के बीच कोई अन्य दिन और स्लॉट बताएं।",
        "ta": "ஞாயிற்றுக்கிழமை டெலிவரி இல்லை. தயவுசெய்து திங்கள்–சனிக்குள் வேறு நாள் மற்றும் நேரத்தைத் தெரிவிக்கவும்.",
    },
    "date_out_of_range": {
        "en": "Re-attempts can only be scheduled from today up to 3 days ahead (Mon–Sat). Please choose a valid day and slot (morning/afternoon/evening).",
        "hinglish": "Re-attempt sirf aaj se agle 3 din (Mon–Sat) ke beech schedule ho sakta hai. Kripya sahi din aur slot batayein.",
        "hi": "दोबारा डिलीवरी केवल आज से अगले 3 दिनों (सोम–शनि) के बीच निर्धारित की जा सकती है। कृपया सही दिन और स्लॉट चुनें।",
        "ta": "மறு-டெலிவரி இன்று முதல் 3 நாட்களுக்குள் (திங்கள்–சனி) மட்டுமே குறிக்க முடியும். சரியான நாள் மற்றும் நேரத்தைத் தேர்ந்தெடுக்கவும்.",
    },
    "ask_missing_address": {
        "en": "To update your address, please share the missing details: {missing}.",
        "hinglish": "Address update karne ke liye kripya ye details bhejein: {missing}.",
        "hi": "पता अपडेट करने के लिए कृपया यह जानकारी भेजें: {missing}.",
        "ta": "முகவரியை மாற்ற தயவுசெய்து இந்த விவரங்களை அனுப்பவும்: {missing}.",
    },
    "ask_missing_slot": {
        "en": "Please also share your preferred {missing} (Mon–Sat, today to +3 days; morning/afternoon/evening).",
        "hinglish": "Kripya apna pasandida {missing} bhi batayein (Mon–Sat, aaj se +3 din; morning/afternoon/evening).",
        "hi": "कृपया अपना पसंदीदा {missing} भी बताएं (सोम–शनि; सुबह/दोपहर/शाम)।",
        "ta": "தயவுசெய்து விரும்பிய {missing} தெரிவிக்கவும் (திங்கள்–சனி; காலை/மதியம்/மாலை).",
    },
    "confirm_reattempt": {
        "en": "Please confirm (Yes) to schedule re-attempt on {date} ({slot}).",
        "hinglish": "Kripya 'Haan' likh kar confirm karein: re-attempt {date} ({slot}).",
        "hi": "कृपया 'हाँ' लिखकर पुष्टि करें: दोबारा डिलीवरी {date} ({slot})।",
        "ta": "தயவுசெய்து 'ஆம்' என உறுதிப்படுத்தவும்: மறு-டெலிவரி {date} ({slot}).",
    },
    "confirm_address": {
        "en": "Please confirm (Yes) to update your address to: {line1}, near {landmark}, PIN {pincode}.",
        "hinglish": "Kripya 'Haan' likh kar naya address confirm karein: {line1}, {landmark} ke paas, PIN {pincode}.",
        "hi": "कृपया 'हाँ' लिखकर नया पता पुष्टि करें: {line1}, {landmark} के पास, पिन {pincode}।",
        "ta": "புதிய முகவரியை 'ஆம்' என உறுதிப்படுத்தவும்: {line1}, {landmark} அருகில், பின்கோடு {pincode}.",
    },
    "tms_submitting": {
        "en": "Thank you for confirming. Submitting your delivery update to our transport system now.",
        "hinglish": "Confirm karne ke liye dhanyavaad. Aapka delivery update transport system ko bheja ja raha hai.",
        "hi": "पुष्टि के लिए धन्यवाद। आपका डिलीवरी अपडेट हमारे सिस्टम को भेजा जा रहा है।",
        "ta": "உறுதிப்படுத்தியதற்கு நன்றி. உங்கள் டெலிவரி புதுப்பிப்பு கணினிக்கு அனுப்பப்படுகிறது.",
    },
    "tms_unknown": {
        "en": "Your request was submitted, and our operations team is verifying the final status with our transport system. No duplicate booking will be made.",
        "hinglish": "Aapka request bhej diya gaya hai aur hamari ops team final status verify kar rahi hai. Koi duplicate booking nahi hogi.",
        "hi": "आपका अनुरोध भेज दिया गया है और हमारी ऑप्स टीम अंतिम स्थिति की पुष्टि कर रही है। कोई डुप्लिकेट बुकिंग नहीं होगी।",
        "ta": "உங்கள் கோரிக்கை அனுப்பப்பட்டது. இறுதி நிலையை எங்கள் குழு சரிபார்க்கிறது. இரட்டை பதிவு செய்யப்படாது.",
    },
    "tms_failed": {
        "en": "We couldn't complete that update with our transport system right now. I've escalated this to our operations desk to assist you.",
        "hinglish": "Abhi transport system par ye update complete nahi ho paya. Maine ise hamari ops team ko bhej diya hai.",
        "hi": "अभी यह अपडेट पूरा नहीं हो सका। सहायता के लिए मैंने इसे हमारी ऑप्स टीम को भेज दिया है।",
        "ta": "இப்போது இந்த புதுப்பிப்பை முடிக்க முடியவில்லை. உதவிக்காக எங்கள் ஆதரவு குழுவிற்கு அனுப்பியுள்ளோம்.",
    },
    "action_done_reattempt": {
        "en": "Done! Your delivery re-attempt is scheduled for {date} ({slot}).",
        "hinglish": "Ho gaya! Aapka re-attempt {date} ({slot}) ke liye schedule kar diya gaya hai.",
        "hi": "हो गया! आपकी डिलीवरी {date} ({slot}) के लिए निर्धारित कर दी गई है।",
        "ta": "முடிந்தது! உங்கள் மறு-டெலிவரி {date} ({slot}) அன்று குறிக்கப்பட்டது.",
    },
    "action_done_address": {
        "en": "Done! Your delivery address has been updated and queued for re-attempt.",
        "hinglish": "Ho gaya! Aapka naya delivery address update kar diya gaya hai.",
        "hi": "हो गया! आपका नया डिलीवरी पता अपडेट कर दिया गया है।",
        "ta": "முடிந்தது! உங்கள் புதிய முகவரி புதுப்பிக்கப்பட்டது.",
    },
    "action_done_prepaid": {
        "en": "Done! Your order has been switched to prepaid and a payment link is being sent.",
        "hinglish": "Ho gaya! Aapka order prepaid mein switch ho gaya hai aur payment link bheja ja raha hai.",
        "hi": "हो गया! आपका ऑर्डर प्रीपेड में बदल दिया गया है और भुगतान लिंक भेजा जा रहा है।",
        "ta": "முடிந்தது! உங்கள் ஆர்டர் ஆன்லைன் கட்டணமாக மாற்றப்பட்டு இணைப்பு அனுப்பப்படுகிறது.",
    },
    "action_done_rto": {
        "en": "Done! Your return (RTO) request has been confirmed. Thank you.",
        "hinglish": "Ho gaya! Aapka return (RTO) confirm kar diya gaya hai. Dhanyavaad.",
        "hi": "हो गया! आपका रिटर्न (RTO) अनुरोध पुष्टि कर दिया गया है। धन्यवाद।",
        "ta": "முடிந்தது! உங்கள் ஆர்டர் திரும்ப அனுப்புதல் (RTO) உறுதி செய்யப்பட்டது. நன்றி.",
    },
}


def _msg(key: str, lang: str, **kwargs: Any) -> str:
    bucket = _MESSAGES[key]
    template = bucket.get(lang) or bucket["en"]
    return template.format(**kwargs) if kwargs else template


def build_opening_message(reason_code: str, brand: str, awb: str, preferred_language: str | None) -> tuple[str, str]:
    lang = preferred_language if preferred_language in _VALID_LANGS else "en"
    rc = reason_code if reason_code in _OPENING_TEMPLATES else "CUSTOMER_NOT_REACHABLE"
    text = _OPENING_TEMPLATES[rc].get(lang, _OPENING_TEMPLATES[rc]["en"]).format(
        brand=brand or "Dellivery", awb=awb
    )
    return text, lang


def build_reminder_message(lang: str) -> str:
    return _msg("reminder", lang if lang in _VALID_LANGS else "en")


def format_tms_result_message(
    action: str,
    tms_status: str,
    lang: str,
    payload: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """
    Generate the customer-facing reply AND final Conversation.status ONLY AFTER
    the TMS write-back completes or reconciles. Never claims success before CONFIRMED.
    Returns (reply_text, final_conversation_status).
    """
    safe_lang = lang if lang in _VALID_LANGS else "en"
    data = payload or {}

    # Local STOP suppression is immediate regardless of remote TMS status
    if action == "opt_out":
        return _msg("opt_out", safe_lang), "OPTED_OUT"

    if tms_status == "CONFIRMED":
        if action == "reattempt":
            return (
                _msg("action_done_reattempt", safe_lang, date=data.get("date", ""), slot=data.get("slot", "")),
                "RESOLVED",
            )
        if action == "address_update":
            return _msg("action_done_address", safe_lang), "RESOLVED"
        if action == "prepaid":
            return _msg("action_done_prepaid", safe_lang), "RESOLVED"
        if action == "rto":
            return _msg("action_done_rto", safe_lang), "CLOSED_RTO"

    if tms_status == "UNKNOWN":
        return _msg("tms_unknown", safe_lang), "HUMAN_REQUESTED"

    return _msg("tms_failed", safe_lang), "HUMAN_REQUESTED"


class ConversationAgent:
    def __init__(
        self,
        gateway: GeminiGateway,
        *,
        pincode_checker: Callable[[str], tuple[bool, str | None]] | None = None,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        """
        pincode_checker(pincode) -> (is_serviceable, pincode_city_or_none)
        Fail-closed: if pincode_checker is None or raises, address updates are
        never silently accepted.
        """
        self.gateway = gateway
        self.pincode_checker = pincode_checker
        self.now_provider = now_provider or (lambda: datetime.now(IST))

    def _reject_disallowed_action(
        self,
        *,
        action: str,
        allowed: frozenset[str],
        state: AgentState,
        lang: str,
        redacted_text: str,
        base_trace: dict[str, Any],
        usage: Any,
    ) -> AgentTurnResult:
        state.clear_pending()
        state.phase = "active"
        if not allowed:
            return AgentTurnResult(
                reply_text=_msg("human_handoff", lang),
                new_status="HUMAN_REQUESTED",
                state=state,
                redacted_text=redacted_text,
                outcome="human_handoff",
                decision_trace={**base_trace, "guardrail": "BRAND_ACTION_BLOCKED", "blocked_action": action},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )
        options_str = ", ".join(sorted(allowed))
        return AgentTurnResult(
            reply_text=_msg("action_not_allowed", lang, options=options_str),
            new_status="ACTIVE",
            state=state,
            redacted_text=redacted_text,
            decision_trace={**base_trace, "guardrail": "BRAND_ACTION_BLOCKED", "blocked_action": action},
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cost_inr=usage.cost_inr,
        )

    def process_turn(
        self,
        customer_text: str,
        *,
        reason_code: str,
        trusted_city: str,
        state: AgentState,
        known_pii: list[str] | None = None,
        allowed_actions: Iterable[str] | None = None,
    ) -> AgentTurnResult:
        effective_allowed = _normalize_allowed_actions(allowed_actions)

        # 1. Deterministic STOP overrides EVERYTHING (including brand config, abuse, pending states)
        if detect_opt_out_signal(customer_text) == OptOutSignal.CLEAR:
            lang = detect_language_hint(customer_text, default=state.language)
            state.language = lang
            state.phase = "active"
            state.clear_pending()
            return AgentTurnResult(
                reply_text=_msg("opt_out", lang),
                new_status="OPTED_OUT",
                state=state,
                redacted_text="[OPT_OUT_STOP]",
                tms_action="opt_out",
                tms_payload={},
                requires_tms_confirmation=True,
                outcome="opt_out",
                decision_trace={"layer": "FAST_PATH_STOP", "language": lang},
            )

        # 2. Local address/PIN extraction + PII redaction BEFORE any Gemini call
        local_addr = extract_address_candidate_locally(customer_text)
        redacted = redact_for_llm(customer_text, known_pii=known_pii)

        # 3. Call Gemini strictly on redacted text
        analysis: GeminiAnalysis = self.gateway.analyze(
            redacted,
            reason_code=reason_code if reason_code in ReasonCode._value2member_map_ else ReasonCode.OTHER,
            state=state.to_gateway_state(),
        )
        ci: CustomerIntent = analysis.intent
        usage = analysis.usage

        lang = ci.language.value if ci.language != Language.UNKNOWN else (redacted.language_hint or state.language or "en")
        state.language = lang
        base_trace = {
            "layer": "LLM_STRUCTURED",
            "intent": ci.intent.value,
            "language": lang,
            "confidence": ci.confidence,
            "redacted_categories": list(redacted.redacted_categories),
        }

        # 4. High-priority safety & control branches (cannot be disabled by BrandConfig)
        if ci.is_abusive or ci.intent == Intent.CLOSE_POLITELY:
            state.clear_pending()
            state.phase = "active"
            return AgentTurnResult(
                reply_text=_msg("close_politely", lang),
                new_status="CLOSED_ABUSIVE",
                state=state,
                redacted_text=redacted.text,
                outcome="close_politely",
                decision_trace={**base_trace, "guardrail": "ABUSE_CLOSE_NO_WRITEBACK"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        if ci.wants_human or ci.intent == Intent.HUMAN_HANDOFF:
            state.clear_pending()
            state.phase = "active"
            return AgentTurnResult(
                reply_text=_msg("human_handoff", lang),
                new_status="HUMAN_REQUESTED",
                state=state,
                redacted_text=redacted.text,
                outcome="human_handoff",
                decision_trace={**base_trace, "guardrail": "HUMAN_HANDOFF_PAUSED"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        if ci.asks_discount or ci.intent == Intent.NO_PROMISE:
            return AgentTurnResult(
                reply_text=_msg("no_promise", lang),
                new_status="ACTIVE",
                state=state,
                redacted_text=redacted.text,
                outcome="no_promise",
                decision_trace={**base_trace, "guardrail": "NO_PROMISE_POLICY"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        if ci.off_topic or ci.intent == Intent.REDIRECT:
            return AgentTurnResult(
                reply_text=_msg("redirect", lang),
                new_status="ACTIVE",
                state=state,
                redacted_text=redacted.text,
                outcome="redirect",
                decision_trace={**base_trace, "guardrail": "OFF_TOPIC_REDIRECT"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        # 5. Pending action confirmation (deterministically validated BEFORE any TMS write)
        if state.pending_action and state.pending_question == "action_confirmation":
            # 5a. Deterministic RTO family-member claim check ("Yes, my brother ordered it" vs
            #     "Yes, correct. Nobody in my family ordered it.")
            if state.pending_action == "rto":
                det_family_claim = detect_family_order_claim(customer_text)
                if det_family_claim or (
                    ci.family_member_placed_order == PendingConfirmation.YES
                    and not _FAMILY_NEGATION_RE.search(customer_text)
                    and ci.pending_confirmation != PendingConfirmation.YES
                ):
                    state.clear_pending()
                    state.phase = "awaiting_slot"
                    return AgentTurnResult(
                        reply_text=_msg("ask_missing_slot", lang, missing="day and time slot"),
                        new_status="ACTIVE",
                        state=state,
                        redacted_text=redacted.text,
                        decision_trace={**base_trace, "transition": "FAMILY_ORDERED_PIVOT_REATTEMPT", "det_family_claim": det_family_claim},
                        prompt_tokens=usage.prompt_tokens,
                        completion_tokens=usage.completion_tokens,
                        cost_inr=usage.cost_inr,
                    )

            # 5b. Deterministic confirmation gate (never let a low-confidence model alone trigger a TMS write)
            det_confirm = detect_explicit_confirmation(customer_text)
            if det_confirm == "no" or (det_confirm == "unclear" and ci.pending_confirmation == PendingConfirmation.NO):
                state.clear_pending()
                state.phase = "active"
                return AgentTurnResult(
                    reply_text=_msg("redirect", lang),
                    new_status="ACTIVE",
                    state=state,
                    redacted_text=redacted.text,
                    decision_trace={**base_trace, "transition": "CONFIRMATION_DECLINED", "det_confirm": det_confirm},
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )

            confirmed_safely = (
                det_confirm == "yes"
                or (
                    det_confirm == "unclear"
                    and ci.pending_confirmation == PendingConfirmation.YES
                    and ci.confidence >= 0.85
                )
            )
            if confirmed_safely:
                return self._finalize_confirmed_action(
                    state=state,
                    lang=lang,
                    trusted_city=trusted_city,
                    allowed=effective_allowed,
                    redacted_text=redacted.text,
                    base_trace={**base_trace, "det_confirm": det_confirm},
                    usage=usage,
                )

            # If customer sent a new address/slot/action instead of confirming, fall through;
            # otherwise ask for a clear Yes/No confirmation.
            if (
                not local_addr.has_any
                and ci.day_offset is None
                and ci.slot is None
                and ci.intent not in {Intent.ADDRESS_UPDATE, Intent.REATTEMPT, Intent.PREPAID, Intent.RTO}
            ):
                return AgentTurnResult(
                    reply_text=_msg("ask_clear_confirmation", lang),
                    new_status="AWAITING_CONFIRMATION",
                    state=state,
                    redacted_text=redacted.text,
                    decision_trace={**base_trace, "guardrail": "UNCLEAR_CONFIRMATION_REASK", "det_confirm": det_confirm},
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )

        # 6. Multi-turn Address Update flow
        if (
            ci.intent == Intent.ADDRESS_UPDATE
            or state.phase == "awaiting_address"
            or local_addr.has_any
        ):
            if "address_update" not in effective_allowed:
                return self._reject_disallowed_action(
                    action="address_update", allowed=effective_allowed, state=state,
                    lang=lang, redacted_text=redacted.text, base_trace=base_trace, usage=usage,
                )
            return self._handle_address_turn(
                state=state,
                local_addr=local_addr,
                lang=lang,
                trusted_city=trusted_city,
                redacted_text=redacted.text,
                base_trace=base_trace,
                usage=usage,
            )

        # 7. Prepaid conversion flow
        if ci.wants_prepaid or ci.intent == Intent.PREPAID:
            if "prepaid" not in effective_allowed:
                return self._reject_disallowed_action(
                    action="prepaid", allowed=effective_allowed, state=state,
                    lang=lang, redacted_text=redacted.text, base_trace=base_trace, usage=usage,
                )
            state.pending_action = "prepaid"
            state.pending_question = "action_confirmation"
            state.phase = "awaiting_confirmation"
            state.prior_intent = Intent.PREPAID.value
            return AgentTurnResult(
                reply_text=_msg("confirm_prepaid", lang),
                new_status="AWAITING_CONFIRMATION",
                state=state,
                redacted_text=redacted.text,
                decision_trace={**base_trace, "transition": "AWAIT_PREPAID_CONFIRM"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        # 8. RTO / "never ordered" flow
        if ci.refuses_order or ci.intent in {Intent.RTO, Intent.VERIFY_ORDER}:
            if "rto" not in effective_allowed:
                return self._reject_disallowed_action(
                    action="rto", allowed=effective_allowed, state=state,
                    lang=lang, redacted_text=redacted.text, base_trace=base_trace, usage=usage,
                )
            state.pending_action = "rto"
            state.pending_question = "action_confirmation"
            state.phase = "awaiting_confirmation"
            state.prior_intent = ci.intent.value
            state.rto_reason = "not_ordered" if ci.intent == Intent.VERIFY_ORDER else "customer_refused"
            return AgentTurnResult(
                reply_text=_msg("confirm_rto", lang),
                new_status="AWAITING_CONFIRMATION",
                state=state,
                redacted_text=redacted.text,
                decision_trace={**base_trace, "transition": "AWAIT_RTO_CONFIRM"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        # 9. Multi-turn Reattempt scheduling flow (IST today..+3, no Sundays)
        if (
            ci.intent == Intent.REATTEMPT
            or state.phase == "awaiting_slot"
            or ci.day_offset is not None
            or ci.slot is not None
        ):
            if "reattempt" not in effective_allowed:
                return self._reject_disallowed_action(
                    action="reattempt", allowed=effective_allowed, state=state,
                    lang=lang, redacted_text=redacted.text, base_trace=base_trace, usage=usage,
                )
            if ci.day_offset is not None:
                date_str, err = resolve_ist_reattempt_date(ci.day_offset, self.now_provider())
                if err in {"SUNDAY_NOT_ALLOWED", "OUT_OF_RANGE"}:
                    state.collected_day_offset = None
                    state.resolved_date_ist = None
                    state.clear_pending()
                    state.phase = "awaiting_slot"
                    msg_key = "sunday_blocked" if err == "SUNDAY_NOT_ALLOWED" else "date_out_of_range"
                    return AgentTurnResult(
                        reply_text=_msg(msg_key, lang),
                        new_status="ACTIVE",
                        state=state,
                        redacted_text=redacted.text,
                        decision_trace={**base_trace, "guardrail": f"IST_{err}"},
                        prompt_tokens=usage.prompt_tokens,
                        completion_tokens=usage.completion_tokens,
                        cost_inr=usage.cost_inr,
                    )
                if date_str:
                    state.collected_day_offset = ci.day_offset
                    state.resolved_date_ist = date_str

            if ci.slot is not None:
                state.collected_slot = ci.slot.value

            missing = []
            if not state.resolved_date_ist:
                missing.append("day")
            if not state.collected_slot:
                missing.append("time slot")

            if missing:
                state.phase = "awaiting_slot"
                state.prior_intent = Intent.REATTEMPT.value
                return AgentTurnResult(
                    reply_text=_msg("ask_missing_slot", lang, missing=" and ".join(missing)),
                    new_status="ACTIVE",
                    state=state,
                    redacted_text=redacted.text,
                    decision_trace={**base_trace, "missing": missing},
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )

            state.pending_action = "reattempt"
            state.pending_question = "action_confirmation"
            state.phase = "awaiting_confirmation"
            state.prior_intent = Intent.REATTEMPT.value
            return AgentTurnResult(
                reply_text=_msg("confirm_reattempt", lang, date=state.resolved_date_ist, slot=state.collected_slot),
                new_status="AWAITING_CONFIRMATION",
                state=state,
                redacted_text=redacted.text,
                decision_trace={**base_trace, "transition": "AWAIT_REATTEMPT_CONFIRM"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        # 10. Default clarify
        return AgentTurnResult(
            reply_text=_msg("redirect", lang),
            new_status="ACTIVE",
            state=state,
            redacted_text=redacted.text,
            decision_trace={**base_trace, "transition": "CLARIFY"},
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cost_inr=usage.cost_inr,
        )

    def _handle_address_turn(
        self,
        *,
        state: AgentState,
        local_addr: Any,
        lang: str,
        trusted_city: str,
        redacted_text: str,
        base_trace: dict[str, Any],
        usage: Any,
    ) -> AgentTurnResult:
        if local_addr.line1:
            state.collected_line1 = local_addr.line1
        if local_addr.landmark:
            state.collected_landmark = local_addr.landmark

        if local_addr.invalid_pincode and not local_addr.pincode:
            state.collected_pincode = None
            state.clear_pending()
            state.phase = "awaiting_address"
            state.prior_intent = Intent.ADDRESS_UPDATE.value
            return AgentTurnResult(
                reply_text=_msg("invalid_pincode", lang, pin=local_addr.invalid_pincode),
                new_status="ACTIVE",
                state=state,
                redacted_text=redacted_text,
                decision_trace={**base_trace, "guardrail": "INVALID_PINCODE_FORMAT", "rejected_pin": local_addr.invalid_pincode},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        if local_addr.pincode:
            if self.pincode_checker is None:
                state.collected_pincode = None
                state.clear_pending()
                state.phase = "active"
                return AgentTurnResult(
                    reply_text=_msg("pincode_check_unavailable", lang),
                    new_status="HUMAN_REQUESTED",
                    state=state,
                    redacted_text=redacted_text,
                    outcome="human_handoff",
                    decision_trace={**base_trace, "guardrail": "PINCODE_CHECKER_UNAVAILABLE_FAIL_CLOSED"},
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )

            try:
                serviceable, pin_city = self.pincode_checker(local_addr.pincode)
            except Exception:
                state.collected_pincode = None
                state.clear_pending()
                state.phase = "active"
                return AgentTurnResult(
                    reply_text=_msg("pincode_check_unavailable", lang),
                    new_status="HUMAN_REQUESTED",
                    state=state,
                    redacted_text=redacted_text,
                    outcome="human_handoff",
                    decision_trace={**base_trace, "guardrail": "PINCODE_CHECK_ERROR_FAIL_CLOSED"},
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )

            if not serviceable:
                state.collected_pincode = None
                state.clear_pending()
                state.phase = "awaiting_address"
                return AgentTurnResult(
                    reply_text=_msg("invalid_pincode", lang, pin=local_addr.pincode),
                    new_status="ACTIVE",
                    state=state,
                    redacted_text=redacted_text,
                    decision_trace={**base_trace, "guardrail": "PINCODE_UNSERVICEABLE", "rejected_pin": local_addr.pincode},
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )

            if pin_city and trusted_city and pin_city.strip().lower() != trusted_city.strip().lower():
                state.collected_pincode = None
                state.clear_pending()
                state.phase = "awaiting_address"
                return AgentTurnResult(
                    reply_text=_msg(
                        "pincode_city_mismatch",
                        lang,
                        pin=local_addr.pincode,
                        pin_city=pin_city.strip(),
                        city=trusted_city.strip(),
                    ),
                    new_status="ACTIVE",
                    state=state,
                    redacted_text=redacted_text,
                    decision_trace={
                        **base_trace,
                        "guardrail": "PINCODE_CITY_MISMATCH",
                        "pin_city": pin_city.strip(),
                        "trusted_city": trusted_city.strip(),
                    },
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )

            state.collected_pincode = local_addr.pincode

        missing = []
        if not state.collected_line1:
            missing.append("house/flat number & street")
        if not state.collected_landmark:
            missing.append("nearby landmark")
        if not state.collected_pincode:
            missing.append("6-digit PIN code")

        if missing:
            state.phase = "awaiting_address"
            state.prior_intent = Intent.ADDRESS_UPDATE.value
            return AgentTurnResult(
                reply_text=_msg("ask_missing_address", lang, missing=", ".join(missing)),
                new_status="ACTIVE",
                state=state,
                redacted_text=redacted_text,
                decision_trace={**base_trace, "missing_address_fields": missing},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        state.pending_action = "address_update"
        state.pending_question = "action_confirmation"
        state.phase = "awaiting_confirmation"
        state.prior_intent = Intent.ADDRESS_UPDATE.value
        return AgentTurnResult(
            reply_text=_msg(
                "confirm_address",
                lang,
                line1=state.collected_line1,
                landmark=state.collected_landmark,
                pincode=state.collected_pincode,
            ),
            new_status="AWAITING_CONFIRMATION",
            state=state,
            redacted_text=redacted_text,
            decision_trace={**base_trace, "transition": "AWAIT_ADDRESS_CONFIRM"},
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cost_inr=usage.cost_inr,
        )

    def _finalize_confirmed_action(
        self,
        *,
        state: AgentState,
        lang: str,
        trusted_city: str,
        allowed: frozenset[str],
        redacted_text: str,
        base_trace: dict[str, Any],
        usage: Any,
    ) -> AgentTurnResult:
        action = state.pending_action

        if action not in allowed:
            return self._reject_disallowed_action(
                action=str(action), allowed=allowed, state=state,
                lang=lang, redacted_text=redacted_text, base_trace=base_trace, usage=usage,
            )

        if action == "reattempt":
            # Re-validate stored date against current IST time (prevents stale/past/Sunday booking)
            date_ok, date_err = validate_stored_ist_date(state.resolved_date_ist, self.now_provider())
            if not date_ok or state.collected_slot not in _VALID_SLOTS:
                state.collected_day_offset = None
                state.resolved_date_ist = None
                state.clear_pending()
                state.phase = "awaiting_slot"
                msg_key = "sunday_blocked" if date_err == "SUNDAY_NOT_ALLOWED" else "date_out_of_range"
                return AgentTurnResult(
                    reply_text=_msg(msg_key, lang),
                    new_status="ACTIVE",
                    state=state,
                    redacted_text=redacted_text,
                    decision_trace={**base_trace, "guardrail": f"STALE_DATE_REJECTED_{date_err}"},
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )

            payload = {
                "date": state.resolved_date_ist,
                "slot": state.collected_slot,
                "note": "Customer confirmed re-attempt via WhatsApp NDR agent",
            }
            state.clear_pending()
            state.phase = "active"
            return AgentTurnResult(
                reply_text=_msg("tms_submitting", lang),
                new_status="ACTIVE",
                state=state,
                redacted_text=redacted_text,
                tms_action="reattempt",
                tms_payload=payload,
                requires_tms_confirmation=True,
                outcome="reattempt",
                decision_trace={**base_trace, "confirmed_action": "reattempt"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        if action == "address_update":
            if not (state.collected_line1 and state.collected_landmark and state.collected_pincode):
                state.clear_pending()
                state.phase = "awaiting_address"
                return AgentTurnResult(
                    reply_text=_msg("ask_missing_address", lang, missing="house/flat number, landmark, and 6-digit PIN code"),
                    new_status="ACTIVE",
                    state=state,
                    redacted_text=redacted_text,
                    decision_trace={**base_trace, "guardrail": "INCOMPLETE_ADDRESS_AT_CONFIRM"},
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    cost_inr=usage.cost_inr,
                )
            payload = {
                "line1": state.collected_line1,
                "landmark": state.collected_landmark,
                "city": trusted_city or "",
                "pincode": state.collected_pincode,
            }
            state.clear_pending()
            state.phase = "active"
            return AgentTurnResult(
                reply_text=_msg("tms_submitting", lang),
                new_status="ACTIVE",
                state=state,
                redacted_text=redacted_text,
                tms_action="address_update",
                tms_payload=payload,
                requires_tms_confirmation=True,
                outcome="address_update",
                decision_trace={**base_trace, "confirmed_action": "address_update"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        if action == "prepaid":
            state.clear_pending()
            state.phase = "active"
            return AgentTurnResult(
                reply_text=_msg("tms_submitting", lang),
                new_status="ACTIVE",
                state=state,
                redacted_text=redacted_text,
                tms_action="prepaid",
                tms_payload={"mode": "prepaid"},
                requires_tms_confirmation=True,
                outcome="prepaid",
                decision_trace={**base_trace, "confirmed_action": "prepaid"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        if action == "rto":
            payload = {"reason": state.rto_reason or "customer_refused"}
            state.clear_pending()
            state.phase = "active"
            return AgentTurnResult(
                reply_text=_msg("tms_submitting", lang),
                new_status="ACTIVE",
                state=state,
                redacted_text=redacted_text,
                tms_action="rto",
                tms_payload=payload,
                requires_tms_confirmation=True,
                outcome="rto",
                decision_trace={**base_trace, "confirmed_action": "rto"},
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cost_inr=usage.cost_inr,
            )

        state.clear_pending()
        state.phase = "active"
        return AgentTurnResult(
            reply_text=_msg("redirect", lang),
            new_status="ACTIVE",
            state=state,
            redacted_text=redacted_text,
            decision_trace={**base_trace, "transition": "UNKNOWN_PENDING_ACTION"},
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cost_inr=usage.cost_inr,
        )