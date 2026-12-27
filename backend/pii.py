"""Local, fixed-vocabulary hints for an external-model gateway.

No customer text is copied to the result. This is not a general-purpose PII
redactor or delivery-intent classifier. A gateway must independently allowlist
every field in the outgoing request; do not send raw messages or history.
"""
from __future__ import annotations

import re
import unicodedata
from enum import Enum
from typing import TypedDict

MAX_MESSAGE_CHARS = 8_000


class PrivacyGateError(Exception):
    """The message must not be sent through the external-model path."""


class OptOutSignal(str, Enum):
    CLEAR = "clear"
    POSSIBLE = "possible"
    NONE = "none"


class SafeModelHints(TypedDict):
    schema_version: int
    language_hint: str
    topic_hints: list[str]
    requires_local_confirmation: bool


LANGUAGE_HINTS = frozenset({"en", "hinglish", "hi", "ta", "unknown"})
TOPIC_HINTS = frozenset({
    "greeting", "delivery_status", "customer_unreachable", "wrong_address",
    "not_ordered", "refusal", "scheduling", "prepaid", "payment",
    "human_support",
})


def _normalize(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if len(text) > MAX_MESSAGE_CHARS:
        raise PrivacyGateError("Message exceeds local processing limit")
    return unicodedata.normalize("NFKC", text).casefold().strip()


# Match explicit opt-out intent before the broad, ambiguous STOP check.
# These expressions are deliberately narrow: CLEAR is only a local signal,
# not proof. Ambiguous requests become POSSIBLE and must pause automation.
_EXACT_STOP = re.compile(r"^stop[\s.!?]*$")
_NEGATED_STOP = re.compile(r"\b(?:don't|dont|do not|never)\s+stop\b")
_BUS_STOP = re.compile(r"\bbus\s+stop\b")

_CLEAR_OPTOUT_PATTERNS = (
    # English: explicitly stop or refuse future contact.
    re.compile(
        r"\bstop\s+(?:sending\s+(?:me\s+)?|send\s+(?:me\s+)?)(?:any\s+)?"
        r"(?:messages?|texts?|sms|whatsapp messages?)\b"
        r"|\bstop\s+(?:texting|messaging|calling|contacting)(?:\s+me)?\b"
    ),
    re.compile(
        r"\b(?:please\s+)?(?:do not|don't|dont)\s+(?:send\s+(?:me\s+)?"
        r"|message\s+|text\s+|call\s+)(?:any\s+)?(?:messages?|texts?|sms|"
        r"calls?|me)\b"
    ),
    re.compile(
        r"\b(?:no more|no further)\s+(?:messages?|texts?|sms|calls?)\b"
        r"|\b(?:unsubscribe|opt[ -]?out)\b"
        r"|\b(?:leave me alone|stop contacting me|(?:do not|don't|dont)\s+contact\s+me)\b"
        r"|\b(?:do not|don't|dont)\s+(?:call|phone)\b"
        r"|\bno more\s+(?:whatsapp|sms)\b"
        r"|\b(?:i do not want|i don't want|i dont want)\s+(?:any\s+)?"
        r"(?:messages?|texts?|sms|calls?)\b"
    ),
    # Hinglish / romanized Hindi.
    re.compile(
        r"\b(?:message|messages|msg|msgs|sms)\s+mat\s+"
        r"(?:bhejo|bhejna|karo|karna)\b"
        r"|\b(?:ab|aage se)\s+(?:message|msg|sms)\s+mat\b"
        r"|\bmujhe\s+(?:message|msg|sms)\s+(?:nahi chahiye|mat bhejo|mat bhejna)\b"
        r"|\b(?:call|phone)\s+mat\s+(?:karo|karna)\b"
    ),
    # Hindi.
    re.compile(
        r"(?:मैसेज|संदेश|एसएमएस)\s*(?:मत|नहीं)\s*(?:भेजो|भेजना|करो|करना)"
        r"|(?:मुझे|हमें)\s*(?:मैसेज|संदेश)\s*(?:नहीं चाहिए|मत भेजो|मत भेजना)"
        r"|(?:कॉल|फोन)\s*(?:मत करो|नहीं करें|मत करना)"
        r"|कोई\s*(?:मैसेज|संदेश)\s*नहीं चाहिए"
    ),
    # Tamil.
    re.compile(
        r"(?:செய்தி|மெசேஜ்|எஸ்எம்எஸ்)\s*(?:அனுப்பாதே|அனுப்ப வேண்டாம்|வேண்டாம்)"
        r"|(?:இனி|மேலும்)\s*(?:செய்தி|மெசேஜ்)\s*(?:அனுப்ப வேண்டாம்|அனுப்பாதே)"
        r"|எனக்கு\s*(?:செய்தி|மெசேஜ்)\s*(?:வேண்டாம்|அனுப்பாதே)"
        r"|என்னை\s*தொடர்பு\s*கொள்ள\s*வேண்டாம்"
        r"|அழைக்க\s*வேண்டாம்"
    ),
)

# A standalone STOP used inside a longer sentence is not automatically a
# definitive opt-out. We pause automation and request local clarification.
_POSSIBLE_OPTOUT = re.compile(
    r"\bstop\b|\b(?:unsubscribe|opt[ -]?out)\b"
    r"|\b(?:mat\s+bhejo|मत\s*भेजो|அனுப்பாதே)"
)


def detect_opt_out_signal(text: str) -> OptOutSignal:
    """Classify a possible opt-out locally; never writes consent to the TMS.

    CLEAR: standalone STOP or explicit no-contact wording.
    POSSIBLE: ambiguous STOP / opt-out-like wording; pause and clarify.
    NONE: no supported signal detected. NONE is not proof of consent.
    """
    normalized = _normalize(text)

    # A negated STOP such as "don't stop my delivery" is not an opt-out.
    if _NEGATED_STOP.search(normalized):
        return OptOutSignal.NONE

    if _EXACT_STOP.fullmatch(normalized):
        return OptOutSignal.CLEAR

    if any(pattern.search(normalized) for pattern in _CLEAR_OPTOUT_PATTERNS):
        return OptOutSignal.CLEAR

    # Avoid treating an ordinary location phrase as an opt-out.
    without_bus_stop = _BUS_STOP.sub(" ", normalized)
    if _POSSIBLE_OPTOUT.search(without_bus_stop):
        return OptOutSignal.POSSIBLE

    return OptOutSignal.NONE


# These patterns only produce candidate topics. A match is not a verified
# intent, and no topic authorizes a TMS write.
_TOPIC_PATTERNS = {
    "greeting": re.compile(
        r"(?<![a-z])(?:hi|hello|hey|namaste|vanakkam)(?![a-z])|नमस्ते|வணக்கம்"
    ),
    "delivery_status": re.compile(
        r"(?<![a-z])(?:where is|where's|track|tracking|status|nahi mila|"
        r"parcel nahi mila|not received|haven't received|have not received)(?![a-z])"
        r"|कहाँ|कहां|எங்கே|கிடைக்கவில்லை"
    ),
    "customer_unreachable": re.compile(
        r"(?<![a-z])(?:unreachable|not reachable|not at home|was not home|"
        r"wasn't home|ghar pe nahi tha|ghar par nahi tha|not available)(?![a-z])"
        r"|घर पर नहीं|घर पे नहीं|வீட்டில் இல்லை"
    ),
    "wrong_address": re.compile(
        r"(?<![a-z])(?:address|location|landmark|pincode|pata|wrong address|"
        r"address issue|change my address|update my address)(?![a-z])"
        r"|पता|पिनकोड|गलत पता|முகவரி|அடையாளம்"
    ),
    "not_ordered": re.compile(
        r"(?<![a-z])(?:not ordered|did not order|didn't order|didnt order|"
        r"never ordered|haven't ordered|have not ordered|did not place this order)(?![a-z])"
        r"|ऑर्डर नहीं किया|ஆர்டர் செய்யவில்லை"
    ),
    "refusal": re.compile(
        r"(?<![a-z])(?:refuse|refused|cancel|don't want it|do not want it)(?![a-z])"
        r"|मना|रद्द|வேண்டாம்|ரத்து"
    ),
    "scheduling": re.compile(
        r"(?<![a-z])(?:reschedule|reattempt|redeliver|tomorrow|today|kal|"
        r"deliver later|come later|deliver again)(?![a-z])|कल|आज|நாளை|இன்று"
    ),
    "prepaid": re.compile(
        r"(?<![a-z])(?:prepaid|pre[ -]?pay)(?![a-z])|प्रीपेड|ப்ரீபெய்ட்"
    ),
    "payment": re.compile(
        r"(?<![a-z])(?:cod|payment|pay)(?![a-z])|भुगतान|பணம்"
    ),
    "human_support": re.compile(
        r"(?<![a-z])(?:human|agent|support|operator)(?![a-z])"
        r"|इंसान|एजेंट|மனிதர்|உதவியாளர்"
    ),
}

_HINGLISH = re.compile(
    r"(?<![a-z])(?:kal|nahi|nahin|mera|meri|mujhe|pata|chahiye|karo|karna|ghar)(?![a-z])"
)
_LATIN = re.compile(r"[a-z]")
_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_TAMIL = re.compile(r"[\u0b80-\u0bff]")


def _language_hint(normalized: str) -> str:
    has_hi = bool(_DEVANAGARI.search(normalized))
    has_ta = bool(_TAMIL.search(normalized))
    if has_hi and has_ta:
        return "unknown"
    if has_hi:
        return "hi"
    if has_ta:
        return "ta"
    if _HINGLISH.search(normalized):
        return "hinglish"
    return "en" if _LATIN.search(normalized) else "unknown"


def build_safe_model_hints(text: str) -> SafeModelHints:
    """Return fixed-vocabulary hints only, or fail closed without echoing text."""
    normalized = _normalize(text)
    if detect_opt_out_signal(text) is not OptOutSignal.NONE:
        raise PrivacyGateError("Opt-out signal requires local handling")

    topics = sorted(
        topic for topic, pattern in _TOPIC_PATTERNS.items()
        if pattern.search(normalized)
    )
    if not topics:
        raise PrivacyGateError("No supported local topic detected")

    return {
        "schema_version": 1,
        "language_hint": _language_hint(normalized),
        "topic_hints": topics,
        "requires_local_confirmation": True,
    }
