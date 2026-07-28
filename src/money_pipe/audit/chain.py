"""Deterministic append-only chains for audit events and payload tombstones."""

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from threading import RLock

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc

from .models import AuditEvent, AuditEventDraft, AuditModelError, Tombstone, TombstoneDraft

GENESIS_HASH = "sha256:" + "0" * 64


class AuditIntegrityError(ValueError):
    """A stable fail-closed reason for chain verification failure."""

    code: str

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class AuditChain:
    """Thread-safe reference implementation of the append-only event chain."""

    __slots__ = ("_events", "_lock")

    def __init__(self) -> None:
        self._events: list[AuditEvent] = []
        self._lock = RLock()

    @property
    def events(self) -> tuple[AuditEvent, ...]:
        with self._lock:
            return tuple(self._events)

    @property
    def head(self) -> str:
        with self._lock:
            return self._events[-1].event_hash if self._events else GENESIS_HASH

    def append(self, draft: AuditEventDraft, *, recorded_at: datetime) -> AuditEvent:
        """Append one event after validating its UTC recording time."""
        if not isinstance(draft, AuditEventDraft):
            raise AuditIntegrityError("audit_event_draft_required")
        _require_utc(recorded_at)
        with self._lock:
            sequence = len(self._events) + 1
            previous_hash = self._events[-1].event_hash if self._events else GENESIS_HASH
            event = build_audit_event(
                sequence=sequence,
                previous_hash=previous_hash,
                draft=draft,
                recorded_at=recorded_at,
            )
            self._events.append(event)
            return event

    def append_tombstone(self, tombstone: Tombstone, *, recorded_at: datetime) -> AuditEvent:
        """Append a deletion event that references, but never embeds, the expired payload."""
        if not isinstance(tombstone, Tombstone):
            raise AuditIntegrityError("tombstone_required")
        return self.append(
            AuditEventDraft(
                event_type="payload.tombstoned",
                entity_ref=tombstone.payload_ref,
                redacted_payload_ref=None,
                source_hash=tombstone.payload_hash,
                causal_parent_refs=(),
                evidence_refs=(tombstone.tombstone_hash, tombstone.payload_hash),
                occurred_at=tombstone.deleted_at,
            ),
            recorded_at=recorded_at,
        )

    def verify(self, events: Iterable[AuditEvent] | None = None) -> None:
        """Verify sequence, links, all content hashes, and the current head."""
        candidates = self.events if events is None else tuple(events)
        previous_hash = GENESIS_HASH
        for expected_sequence, event in enumerate(candidates, start=1):
            if not isinstance(event, AuditEvent) or event.sequence != expected_sequence:
                raise AuditIntegrityError("audit_sequence_mismatch")
            if event.previous_hash != previous_hash:
                raise AuditIntegrityError("audit_previous_hash_mismatch")
            try:
                draft = AuditEventDraft(
                    event_type=event.event_type,
                    entity_ref=event.entity_ref,
                    redacted_payload_ref=event.redacted_payload_ref,
                    source_hash=event.source_hash,
                    causal_parent_refs=event.causal_parent_refs,
                    evidence_refs=event.evidence_refs,
                    occurred_at=event.occurred_at,
                )
            except AuditModelError:
                raise AuditIntegrityError("audit_record_invalid") from None
            expected_hash = _audit_event_hash(
                event.sequence,
                event.previous_hash,
                draft,
                event.recorded_at,
            )
            if event.event_hash != expected_hash:
                raise AuditIntegrityError("audit_event_hash_mismatch")
            previous_hash = event.event_hash


class TombstoneCatalog:
    """Append-only deletion catalogue whose head can be anchored off-host."""

    __slots__ = ("_lock", "_tombstones")

    def __init__(self) -> None:
        self._tombstones: list[Tombstone] = []
        self._lock = RLock()

    @property
    def tombstones(self) -> tuple[Tombstone, ...]:
        with self._lock:
            return tuple(self._tombstones)

    @property
    def head(self) -> str:
        with self._lock:
            return self._tombstones[-1].tombstone_hash if self._tombstones else GENESIS_HASH

    def append(self, draft: TombstoneDraft) -> Tombstone:
        """Append one immutable deletion fact."""
        if not isinstance(draft, TombstoneDraft):
            raise AuditIntegrityError("tombstone_draft_required")
        with self._lock:
            if any(item.payload_ref == draft.payload_ref for item in self._tombstones):
                raise AuditIntegrityError("duplicate_tombstone")
            sequence = len(self._tombstones) + 1
            previous_hash = (
                self._tombstones[-1].tombstone_hash if self._tombstones else GENESIS_HASH
            )
            tombstone_hash = _tombstone_hash(sequence, previous_hash, draft)
            tombstone = Tombstone(
                sequence=sequence,
                previous_hash=previous_hash,
                payload_ref=draft.payload_ref,
                payload_hash=draft.payload_hash,
                deletion_reason=draft.deletion_reason,
                deleted_at=draft.deleted_at,
                tombstone_hash=tombstone_hash,
            )
            self._tombstones.append(tombstone)
            return tombstone

    def verify(self, tombstones: Iterable[Tombstone] | None = None) -> None:
        """Verify sequence, link, and content hash for every deletion fact."""
        candidates = self.tombstones if tombstones is None else tuple(tombstones)
        previous_hash = GENESIS_HASH
        for expected_sequence, tombstone in enumerate(candidates, start=1):
            if not isinstance(tombstone, Tombstone) or tombstone.sequence != expected_sequence:
                raise AuditIntegrityError("tombstone_sequence_mismatch")
            if tombstone.previous_hash != previous_hash:
                raise AuditIntegrityError("tombstone_previous_hash_mismatch")
            try:
                draft = TombstoneDraft(
                    payload_ref=tombstone.payload_ref,
                    payload_hash=tombstone.payload_hash,
                    deletion_reason=tombstone.deletion_reason,
                    deleted_at=tombstone.deleted_at,
                )
            except AuditModelError:
                raise AuditIntegrityError("tombstone_record_invalid") from None
            expected_hash = _tombstone_hash(tombstone.sequence, tombstone.previous_hash, draft)
            if tombstone.tombstone_hash != expected_hash:
                raise AuditIntegrityError("tombstone_hash_mismatch")
            previous_hash = tombstone.tombstone_hash


def _audit_event_hash(
    sequence: int,
    previous_hash: str,
    draft: AuditEventDraft,
    recorded_at: datetime,
) -> str:
    canonical = json.dumps(
        [
            "AUDIT_EVENT_V1",
            sequence,
            previous_hash,
            draft.event_type,
            draft.entity_ref,
            draft.redacted_payload_ref,
            draft.source_hash,
            list(draft.causal_parent_refs),
            list(draft.evidence_refs),
            draft.occurred_at.isoformat(),
            recorded_at.isoformat(),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return _chained_hash(previous_hash, canonical)


def build_audit_event(
    *,
    sequence: int,
    previous_hash: str,
    draft: AuditEventDraft,
    recorded_at: datetime,
) -> AuditEvent:
    """Purely build one chain event for in-memory and transaction-local writers."""
    if (
        isinstance(sequence, bool)
        or not isinstance(sequence, int)
        or sequence <= 0
    ):
        raise AuditIntegrityError("positive_audit_sequence_required")
    if not isinstance(draft, AuditEventDraft):
        raise AuditIntegrityError("audit_event_draft_required")
    if not is_canonical_sha256_reference(previous_hash):
        raise AuditIntegrityError("canonical_previous_hash_required")
    _require_utc(recorded_at)
    return AuditEvent(
        sequence=sequence,
        previous_hash=previous_hash,
        event_type=draft.event_type,
        entity_ref=draft.entity_ref,
        redacted_payload_ref=draft.redacted_payload_ref,
        source_hash=draft.source_hash,
        causal_parent_refs=draft.causal_parent_refs,
        evidence_refs=draft.evidence_refs,
        occurred_at=draft.occurred_at,
        recorded_at=recorded_at,
        event_hash=_audit_event_hash(
            sequence,
            previous_hash,
            draft,
            recorded_at,
        ),
    )


def _tombstone_hash(sequence: int, previous_hash: str, draft: TombstoneDraft) -> str:
    canonical = json.dumps(
        [
            "TOMBSTONE_V1",
            sequence,
            previous_hash,
            draft.payload_ref,
            draft.payload_hash,
            draft.deletion_reason,
            draft.deleted_at.isoformat(),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return _chained_hash(previous_hash, canonical)


def _chained_hash(previous_hash: str, canonical: bytes) -> str:
    if not is_canonical_sha256_reference(previous_hash):
        raise AuditIntegrityError("canonical_previous_hash_required")
    previous_digest = bytes.fromhex(previous_hash.removeprefix("sha256:"))
    return f"sha256:{hashlib.sha256(previous_digest + canonical).hexdigest()}"


def _require_utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except TypeError, ValueError:
        raise AuditIntegrityError("utc_datetime_required") from None
