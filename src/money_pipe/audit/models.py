"""Immutable reference-only audit and tombstone records."""

import re
from dataclasses import dataclass
from datetime import datetime

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc

_EVENT_TYPE = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_REFERENCE = re.compile(
    r"[a-z][a-z0-9_]{1,31}:"
    r"(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{64})\Z"
)
_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


class AuditModelError(ValueError):
    """Reject unsafe audit metadata without echoing caller-controlled values."""

    code: str

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class AuditEventDraft:
    """Reference-only facts to append to the audit hash chain."""

    event_type: str
    entity_ref: str
    redacted_payload_ref: str | None
    source_hash: str | None
    causal_parent_refs: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_pattern(self.event_type, _EVENT_TYPE, "safe_event_type_required")
        _require_pattern(self.entity_ref, _REFERENCE, "safe_entity_ref_required")
        if self.redacted_payload_ref is not None:
            _require_pattern(
                self.redacted_payload_ref,
                _REFERENCE,
                "safe_payload_ref_required",
            )
        if self.source_hash is not None:
            _require_hash(self.source_hash, "canonical_source_hash_required")
        for parent in self.causal_parent_refs:
            _require_hash(parent, "canonical_parent_hash_required")
        for evidence in self.evidence_refs:
            _require_hash(evidence, "canonical_evidence_hash_required")
        _require_utc(self.occurred_at)


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """An immutable draft plus ordering and integrity metadata."""

    sequence: int
    previous_hash: str
    event_type: str
    entity_ref: str
    redacted_payload_ref: str | None
    source_hash: str | None
    causal_parent_refs: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    occurred_at: datetime
    recorded_at: datetime
    event_hash: str


@dataclass(frozen=True, slots=True)
class TombstoneDraft:
    """Deletion fact for a separately retained redacted payload."""

    payload_ref: str
    payload_hash: str
    deletion_reason: str
    deleted_at: datetime

    def __post_init__(self) -> None:
        _require_pattern(self.payload_ref, _REFERENCE, "safe_payload_ref_required")
        _require_hash(self.payload_hash, "canonical_payload_hash_required")
        _require_pattern(self.deletion_reason, _REASON_CODE, "safe_deletion_reason_required")
        _require_utc(self.deleted_at)


@dataclass(frozen=True, slots=True)
class Tombstone:
    """One immutable entry in the tombstone catalogue hash chain."""

    sequence: int
    previous_hash: str
    payload_ref: str
    payload_hash: str
    deletion_reason: str
    deleted_at: datetime
    tombstone_hash: str


def _require_pattern(value: str, pattern: re.Pattern[str], code: str) -> None:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise AuditModelError(code)


def _require_hash(value: str, code: str) -> None:
    if not isinstance(value, str) or not is_canonical_sha256_reference(value):
        raise AuditModelError(code)


def _require_utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except TypeError, ValueError:
        raise AuditModelError("utc_datetime_required") from None
