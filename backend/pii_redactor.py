"""Local PII redaction, STOP detection, and address extraction for Dellivery.

All raw customer messages pass through this module BEFORE any external LLM call
or application log. Raw addresses, phone numbers, emails, and PIN codes are
extracted locally and stripped so third-party AI logs never receive PII.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
import re
import unicodedata

class OptOutSignal(str, Enum):
    NONE = "none"
    CLEAR = "clear"

_REDACTION_SEAL = object()


@dataclass(frozen=True, slots=True, init=False)
class RedactedMessage:
    """A message produced by the local redaction pipeline."""

    text: str
    language_hint: str
    redacted_categories: tuple[str, ...]
    _seal: object = field(repr=False, compare=False)

    def __init__(
        self,
        text: str,
        language_hint: str,
        redacted_categories: tuple[str, ...],
        *,
        _seal: object = None,
    ):
        if _seal is not _REDACTION_SEAL:
            raise TypeError("RedactedMessage must be created by the local redactor")

        object.__setattr__(self, "text", text)
        object.__setattr__(self, "language_hint", language_hint)
        object.__setattr__(self, "redacted_categories", redacted_categories)
        object.__setattr__(self, "_seal", _seal)


def _new_redacted_message(
    text: str,
    language_hint: str,
    redacted_categories: tuple[str, ...],
) -> RedactedMessage:
    return RedactedMessage(
        text=text,
        language_hint=language_hint,
        redacted_categories=redacted_categories,
        _seal=_REDACTION_SEAL,
    )


def is_trusted_redacted_message(obj: object) -> bool:
    return (
        isinstance(obj, RedactedMessage)
        and getattr(obj, "_seal", None) is _REDACTION_SEAL
        and isinstance(obj.text, str)
        and isinstance(obj.language_hint, str)
        and isinstance(obj.redacted_categories, tuple)
    )


@dataclass(frozen=True, slots=True)
class LocalAddressCandidate:
    line1: str | None = None
    landmark: str | None = None
    pincode: str | None = None
    invalid_pincode: str | None = None

    @property
    def has_any(self) -> bool:
        return any((self.line1, self.landmark, self.pincode, self.invalid_pincode))


# --- Language Detection ---
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")
_HINGLISH_MARKERS = re.compile(
    r"\b(?:kal|parso|aaj|subah|dopahar|shaam|sham|nahi|nhi|haan|han|sahi|hai|"
    r"galat|bhejo|bhejna|band|karo|karna|ghar|paas|ke|ka|ki|mein|main|mera|"
    r"kya|kyun|pagal|bekaar|dimaag|chahiye|bhej|do|toh|le|lunga|lijiye|ji|"
    r"theek|thik|abhi|baad|mat|khao|wapas|order\s+hi\s+nahi|pehle)\b",
    re.IGNORECASE,
)


def detect_language_hint(text: str, default: str = "en") -> str:
    if not text or not text.strip():
        return default
    if _TAMIL_RE.search(text):
        return "ta"
    if _DEVANAGARI_RE.search(text):
        return "hi"
    if _HINGLISH_MARKERS.search(text):
        return "hinglish"
    return "en"


_EXACT_STOP_RE = re.compile(
    r"^\s*(?:please[\s,]+)?"
    r"(?:stop|unsubscribe|opt[\s-]*out|cancel\s+(?:messages?|updates?)|"
    r"रोकें|बंद\s+करें|मैसेज\s+बंद\s+करो|"
    r"நிறுத்து|நிறுத்துங்கள்)"
    r"(?:[\s,]+please)?[\s.!?,।]*$",
    re.IGNORECASE,
)

_PHRASE_STOP_RE = re.compile(
    r"(?:"
    r"\bstop\s+(?:messaging|messages?|texting|contacting)\b"
    r"|\bstop\s+sending\s+(?:me\s+)?(?:messages?|texts?|whatsapp|sms)\b"
    r"|\b(?:don't|dont|do not)\s+(?:send|message|text|contact)\s+me"
    r"(?:\s+(?:any\s+)?more|\s+again)?(?:\s+(?:messages?|texts?|whatsapp))?"
    r"|\bno\s+more\s+(?:messages?|texts?|whatsapp)\b"
    r"|\b(?:mujhe\s+)?(?:ab\s+)?(?:message|messages|whatsapp|sms)\s+mat\s+(?:bhejo|bhejna|bheje)\b"
    r"|\b(?:stop|message|whatsapp|sms)?\s*bhejna\s+band\s+karo\b"
    r"|\bdubara\s+(?:message|msg)\s+mat\s+karna\b"
    r"|(?:मुझे\s+)?(?:अब\s+)?(?:मैसेज|संदेश)\s+मत\s+भेज(?:ें|ना|ो)"
    r"|(?:मैसेज|संदेश)\s+भेजना\s+बंद\s+कर(?:ें|ो)"
    r"|(?:எனக்கு\s+)?(?:இனி\s+)?(?:செய்தி|மெசேஜ்)\s+"
    r"(?:அனுப்பாதீர்கள்|அனுப்பாதே|அனுப்ப\s+வேண்டாம்)"
    r")",
    re.IGNORECASE,
)


def detect_opt_out_signal(text: str) -> OptOutSignal:
    if not isinstance(text, str) or not text.strip():
        return OptOutSignal.NONE

    normalized = unicodedata.normalize("NFKC", text).casefold().strip()

    if _EXACT_STOP_RE.fullmatch(normalized):
        return OptOutSignal.CLEAR

    if _PHRASE_STOP_RE.search(normalized):
        return OptOutSignal.CLEAR

    return OptOutSignal.NONE


# --- PII Regex Patterns ---
PHONE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:\+?91[\s-]*|0[\s-]*)?[6-9](?:[\s-]?\d){9}(?![A-Za-z0-9])"
)

EMAIL_PATTERN = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)

# Labelled PIN (captures valid 6-digit AND invalid 4-5 or 7-8 digit typos like "pincode 41102")
LABELLED_PIN_PATTERN = re.compile(
    r"(?i)(\b(?:pin\s*code|pincode|pin|zip)\b|पिन\s*कोड|पिनकोड|पिन|பின்\s*கோடு|பின்கோடு|பின்)"
    r"(\s*(?:is|hai|h|:|=|-)?\s*)(\d{3}\s?\d{3}|\d{4,8})(?![A-Za-z0-9])"
)

# Standalone 6-digit Indian PIN code (avoids AWBs like DLVSAMPLE100000)
STANDALONE_VALID_PIN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])([1-9]\d{2}\s?\d{3})(?![A-Za-z0-9])"
)

# Standalone 5-digit typo PIN when customer is replying to an address/pincode prompt
STANDALONE_TYPO_PIN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])([1-9]\d{4})(?![A-Za-z0-9])"
)

# Clauses split on sentence boundaries including Hindi danda
CLAUSE_SPLIT_PATTERN = re.compile(r"([^.!?\n;।]+)")

# House/Block alphanumeric codes like "B-17", "A-42/2", "C-108", "14/B"
BLOCK_HOUSE_CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{1,2}-\d{1,4}(?:/[A-Za-z0-9]+)?(?![A-Za-z0-9])")

# Strong address keywords across English, Hinglish, Hindi, Tamil
STRONG_ADDRESS_HINT = re.compile(
    r"(?i)"
    r"\b(?:flat|house\s*no|house|h\.?\s*no|door\s*no|d\.?\s*no|plot|apartment|apt\.?|"
    r"tower|wing|sector|phase|block|colony|nagar|vihar|enclave|layout|extension|extn\.?|"
    r"park|society|residency|heights|gali|lane|marg|chowk|mohalla|taluka|tehsil|mandal|"
    r"landmark|cross)\b"
    r"|फ्लैट|मकान|घर\s*नं|प्लॉट|सेक्टर|कॉलोनी|अपार्टमेंट|विहार|मोहल्ला|गली|नगर|लैंडमार्क|पार्क"
    r"|பிளாட்|அபார்ட்மெண்ட்|செக்டர்|காலனி|நகர்|தெரு|சாலை|கதவு|வீட்டு",
)

WEAK_ADDRESS_HINT = re.compile(
    r"(?i)"
    r"\b(?:road|rd|street|st|floor|building|bldg|villa|village|district|"
    r"near|opposite|opp\.?|behind|beside|ke\s+paas|ke\s+samne|ke\s+peeche|main)\b"
    r"|\[PINCODE\]"
    r"|रोड|मार्ग|जिला|गाँव|के\s*पास|के\s*सामने|के\s*पीछे"
    r"|அருகில்|எதிரில்|பின்புறம்|மாவட்டம்|கிராமம்|வீடு",
)

# Lead-in phrases that precede an actual address within the same sentence
ADDRESS_LEADIN_RE = re.compile(
    r"(?i)^(?:"
    r"(?:the\s+)?(?:my\s+)?(?:new\s+|correct\s+|updated\s+|full\s+|delivery\s+)*address\s*(?:is|hai|:|=|-)?\s*|"
    r"it\s+is\s+|"
    r"full\s+address\s*[:=-]\s*|"
    r"नया\s+पता\s*[:=-]?\s*|"
    r"सही\s+पता\s*[:=-]?\s*|"
    r"புதிய\s+முகவரி\s*[:=-]?\s*"
    r")+",
)

# Intent-only preamble sentences that should NOT be treated as part of line1
PREAMBLE_ONLY_RE = re.compile(
    r"(?i)^(?:"
    r"(?:the\s+)?address\s+(?:is\s+)?(?:wrong|galat|incorrect)|"
    r"address\s+galat\s+hai|"
    r"house\s+no\.?\s+is\s+missing|"
    r"ghar\s+ka\s+number\s+missing\s+tha|"
    r"पता\s+गलत\s+है|"
    r"घर\s+का\s+नंबर\s+नहीं\s+था|"
    r"मकान\s+नंबर\s+नहीं\s+था|"
    r"முகவரி\s+தவறு|"
    r"வீட்டு\s+எண்\s+இல்லை"
    r")\s*$"
)

# Landmark extraction patterns (ordered from most specific to general)
# Pattern A: "near <landmark>" / "landmark <landmark>" / "opposite <landmark>"
_LANDMARK_PREFIX_RE = re.compile(
    r"(?i)(?:,\s*|\s+)(?:landmark\s*[:=-]?\s*|near\s+|opposite\s+|opp\.?\s+|behind\s+|beside\s+)"
    r"([^,.;\n।]+)"
)
# Pattern B: "<landmark> ke paas / के पास / அருகில்" (postfix landmark in Hinglish/Hindi/Tamil)
_LANDMARK_POSTFIX_RE = re.compile(
    r"(?i)(?:,\s*)([^,.;\n।]+?)\s*(?:ke\s+paas|ke\s+samne|ke\s+peeche|के\s*पास|के\s*सामने|के\s*पीछे|அருகில்|எதிரில்)(?=\s|[,.;\n।]|$)"
)

# Trailing PIN cleanup inside landmark or line1
_TRAILING_PIN_CLEAN_RE = re.compile(
    r"(?i)(?:,\s*|\s+)(?:(?:pin\s*code|pincode|pin|zip|पिन\s*कोड|पिनकोड|पिन|பின்\s*கோடு|பின்கோடு|பின்)\s*(?:is|hai|h|:|=|-)?\s*)?\d{4,8}\s*$"
)


def _strip_pin_fragment(text: str) -> str:
    cleaned = _TRAILING_PIN_CLEAN_RE.sub("", text).strip(" ,.-:;")
    return cleaned


def extract_address_candidate_locally(text: str) -> LocalAddressCandidate:
    """
    Deterministically extract line1, landmark, valid 6-digit pincode, or invalid
    typo pincode directly from raw customer text WITHOUT calling any LLM.
    """
    if not isinstance(text, str) or not text.strip():
        return LocalAddressCandidate()

    valid_pin: str | None = None
    invalid_pin: str | None = None

    # 1. Extract PIN (labelled first so 5-digit typos like "pincode 41102" are caught!)
    labelled_match = LABELLED_PIN_PATTERN.search(text)
    if labelled_match:
        raw_digits = re.sub(r"\s+", "", labelled_match.group(3))
        if len(raw_digits) == 6 and raw_digits[0] != "0":
            valid_pin = raw_digits
        else:
            invalid_pin = raw_digits
    else:
        standalone_valid = STANDALONE_VALID_PIN_PATTERN.search(text)
        if standalone_valid:
            valid_pin = re.sub(r"\s+", "", standalone_valid.group(1))
        else:
            # Check standalone 5-digit PIN only if text looks like a PIN correction or address
            if (
                re.search(r"(?i)\b(?:sorry|pin|code|hai|address|landmark|near)\b|பின்|पिन", text)
                or BLOCK_HOUSE_CODE_RE.search(text)
                or STRONG_ADDRESS_HINT.search(text)
            ):
                typo_m = STANDALONE_TYPO_PIN_PATTERN.search(text)
                if typo_m:
                    invalid_pin = typo_m.group(1)

    # 2. Split into sentences and locate the address sentence (skipping intent preambles)
    sentences = [s.strip() for s in re.split(r"[.!?\n;।]+", text) if s.strip()]
    addr_sentence: str | None = None
    for s in sentences:
        if PREAMBLE_ONLY_RE.match(s):
            continue
        # Remove leading "It is ", "Full address: ", etc.
        candidate = ADDRESS_LEADIN_RE.sub("", s).strip()
        if not candidate:
            continue
        has_addr_signal = (
            bool(STRONG_ADDRESS_HINT.search(candidate))
            or bool(BLOCK_HOUSE_CODE_RE.search(candidate))
            or bool(_LANDMARK_PREFIX_RE.search(candidate))
            or bool(_LANDMARK_POSTFIX_RE.search(candidate))
        )
        if has_addr_signal:
            addr_sentence = candidate
            break

    if not addr_sentence:
        return LocalAddressCandidate(
            line1=None,
            landmark=None,
            pincode=valid_pin,
            invalid_pincode=invalid_pin,
        )

    # 3. Extract landmark and isolate line1 before the landmark/pin
    landmark: str | None = None
    line1_raw = addr_sentence

    m_post = _LANDMARK_POSTFIX_RE.search(addr_sentence)
    m_pre = _LANDMARK_PREFIX_RE.search(addr_sentence)

    if m_post and (not m_pre or m_post.start() < m_pre.start()):
        landmark = _strip_pin_fragment(m_post.group(1))
        line1_raw = addr_sentence[: m_post.start()]
    elif m_pre:
        landmark = _strip_pin_fragment(m_pre.group(1))
        line1_raw = addr_sentence[: m_pre.start()]

    line1_clean = _strip_pin_fragment(line1_raw)
    # Remove any lingering labelled PIN inside line1
    line1_clean = LABELLED_PIN_PATTERN.sub("", line1_clean).strip(" ,.-:;")
    if not line1_clean or len(line1_clean) < 3:
        line1_clean = None

    if landmark and len(landmark) < 2:
        landmark = None

    return LocalAddressCandidate(
        line1=line1_clean,
        landmark=landmark,
        pincode=valid_pin,
        invalid_pincode=invalid_pin,
    )


def _expand_known_pii(known_pii: Iterable[str] | str | None) -> list[str]:
    if not known_pii:
        return []
    raw_items = [known_pii] if isinstance(known_pii, str) else list(known_pii)
    expanded: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if len(cleaned) < 3:
            continue
        expanded.add(cleaned)
        if "," in cleaned:
            for part in cleaned.split(","):
                p = part.strip()
                if len(p) >= 4:
                    expanded.add(p)
    return sorted(expanded, key=len, reverse=True)


def _mask_known_value(text: str, value: str) -> tuple[str, bool]:
    digits = re.sub(r"\D", "", value)
    if len(digits) >= 10 and re.fullmatch(r"[\d\s+\-()]+", value):
        last10 = digits[-10:]
        flex_phone = (
            r"(?<![A-Za-z0-9])(?:\+?91[\s-]*|0[\s-]*)?"
            + r"[\s-]*".join(last10)
            + r"(?![A-Za-z0-9])"
        )
        new_text, count = re.subn(flex_phone, "[PHONE]", text)
        return new_text, count > 0

    escaped = re.escape(value)
    prefix = r"(?<!\w)" if value[0].isalnum() else ""
    suffix = r"(?!\w)" if value[-1].isalnum() else ""
    new_text, count = re.subn(
        f"{prefix}{escaped}{suffix}", "[PERSONAL_INFO]", text, flags=re.IGNORECASE
    )
    return new_text, count > 0


def _mask_address_clause(clause: str) -> tuple[str, bool]:
    leading_ws = clause[: len(clause) - len(clause.lstrip())]
    stripped = clause.strip()
    if not stripped:
        return clause, False

    # Never mask pure intent preambles like "The address is wrong" or "முகவரி தவறு"
    if PREAMBLE_ONLY_RE.match(stripped):
        return clause, False

    has_strong = bool(STRONG_ADDRESS_HINT.search(stripped))
    has_block_code = bool(BLOCK_HOUSE_CODE_RE.search(stripped))
    has_landmark = bool(_LANDMARK_PREFIX_RE.search(stripped) or _LANDMARK_POSTFIX_RE.search(stripped))
    weak_hits = len(WEAK_ADDRESS_HINT.findall(stripped))
    has_digit = bool(re.search(r"\d", stripped))

    is_address = (
        has_strong
        or has_block_code
        or has_landmark
        or weak_hits >= 2
        or (weak_hits == 1 and has_digit)
    )
    if not is_address:
        return clause, False

    # Preserve leading "It is " / "Full address: " label if present, mask the actual address value
    lead_m = ADDRESS_LEADIN_RE.match(stripped)
    if lead_m and lead_m.end() < len(stripped):
        prefix = stripped[: lead_m.end()]
        return f"{leading_ws}{prefix}[ADDRESS]", True

    return f"{leading_ws}[ADDRESS]", True


def redact_for_llm(
    text: str,
    known_pii: Iterable[str] | str | None = None,
) -> RedactedMessage:
    """
    Redact PII (known customer data, phones, emails, PIN codes, and English/
    Hinglish/Hindi/Tamil addresses) and return a trusted RedactedMessage.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")

    lang_hint = detect_language_hint(text)
    categories: set[str] = set()
    result = text

    # 1. Known shipment PII (name, phone, old address)
    for value in _expand_known_pii(known_pii):
        result, changed = _mask_known_value(result, value)
        if changed:
            categories.add("known_pii")

    # 2. Phones & emails
    result, n = PHONE_PATTERN.subn("[PHONE]", result)
    if n:
        categories.add("phone")
    result, n = EMAIL_PATTERN.subn("[EMAIL]", result)
    if n:
        categories.add("email")

    # 3. Labelled PINs (including 5-digit typos) & standalone 6-digit PINs
    result, n = LABELLED_PIN_PATTERN.subn(r"\1\2[PINCODE]", result)
    if n:
        categories.add("pincode")
    result, n = STANDALONE_VALID_PIN_PATTERN.subn("[PINCODE]", result)
    if n:
        categories.add("pincode")

    # 4. Mask address clauses while preserving non-address intent clauses
    parts = CLAUSE_SPLIT_PATTERN.split(result)
    for i in range(1, len(parts), 2):
        masked, changed = _mask_address_clause(parts[i])
        if changed:
            parts[i] = masked
            categories.add("address")
    result = "".join(parts)

    return _new_redacted_message(
        text=result,
        language_hint=lang_hint,
        redacted_categories=tuple(sorted(categories)),
    )
