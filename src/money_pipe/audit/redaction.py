"""In-memory irreversible secret redaction before persistence."""

import hashlib
import re
import unicodedata
from dataclasses import dataclass

REDACTION_VERSION = "REDACTION_V1"


class RedactionError(ValueError):
    """Reject unsafe input using a stable code without reflecting the value."""

    code: str

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class RedactedPayload:
    """The only representation allowed to cross the persistence boundary."""

    source_hash: str
    redacted_canonical_text: str
    redaction_version: str = REDACTION_VERSION


_SENSITIVE_FIELD_PATTERN = (
    r"api[_-]?key|api[_-]?secret|secret(?:[_-]?key)?|token|bot[_-]?token|"
    r"authorization|password|passphrase"
)
_JSON_SECRET = re.compile(
    rf'(?P<prefix>"(?P<name>{_SENSITIVE_FIELD_PATTERN})"\s*:\s*")'
    r'(?P<value>[^"\r\n]*)(?P<suffix>")',
    re.IGNORECASE,
)
_QUOTED_ASSIGNED_SECRET = re.compile(
    rf"(?P<prefix>\b(?P<name>{_SENSITIVE_FIELD_PATTERN})\b\s*[:=]\s*)"
    r"(?P<quote>[\"'])(?P<value>.*?)(?P=quote)",
    re.IGNORECASE,
)
_ASSIGNED_SECRET = re.compile(
    rf"(?P<prefix>\b(?P<name>{_SENSITIVE_FIELD_PATTERN})\b\s*[:=]\s*)"
    r"(?:Bearer\s+)?"
    r"(?P<value>[^\s,;\"']+)",
    re.IGNORECASE,
)
_TELEGRAM_BOT_TOKEN = re.compile(r"(?<![A-Za-z0-9_])\d{6,12}:[A-Za-z0-9_-]{30,50}(?![A-Za-z0-9_])")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----.*?"
    r"-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
    re.DOTALL,
)


def redact_and_hash(raw: str) -> RedactedPayload:
    """Hash original bytes in memory, normalize text, and irreversibly redact secrets."""
    if not isinstance(raw, str):
        raise RedactionError("text_input_required")

    source_hash = f"sha256:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"
    canonical = unicodedata.normalize("NFC", raw.replace("\r\n", "\n").replace("\r", "\n"))
    redacted = _PRIVATE_KEY.sub("[REDACTED:PRIVATE_KEY]", canonical)
    redacted = _TELEGRAM_BOT_TOKEN.sub("[REDACTED:TELEGRAM_BOT_TOKEN]", redacted)
    redacted = _JSON_SECRET.sub(_replace_json_secret, redacted)
    redacted = _QUOTED_ASSIGNED_SECRET.sub(_replace_assigned_secret, redacted)
    redacted = _ASSIGNED_SECRET.sub(_replace_assigned_secret, redacted)
    return RedactedPayload(source_hash=source_hash, redacted_canonical_text=redacted)


def _redaction_label(name: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_") or "SECRET"


def _replace_json_secret(match: re.Match[str]) -> str:
    label = _redaction_label(match.group("name"))
    return f"{match.group('prefix')}[REDACTED:{label}]{match.group('suffix')}"


def _replace_assigned_secret(match: re.Match[str]) -> str:
    label = _redaction_label(match.group("name"))
    return f"{match.group('prefix')}[REDACTED:{label}]"
