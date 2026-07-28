"""One-year payload TTL and seven-year audit-retention controls."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from money_pipe.audit.anchor import AnchorAction, AnchorCoordinator
from money_pipe.audit.chain import AuditChain, TombstoneCatalog
from money_pipe.audit.emitter import CausalAuditEmitter
from money_pipe.audit.models import Tombstone, TombstoneDraft
from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc

MINIMUM_PAYLOAD_TTL = timedelta(days=365)
MINIMUM_AUDIT_RETENTION_YEARS = 7


class RetentionError(SafeDomainError):
    """A payload or audit-retention operation violates immutable policy."""


@dataclass(frozen=True, slots=True)
class RetainedPayload:
    """Redacted canonical text retained separately from immutable audit rows."""

    payload_ref: str
    payload_hash: str
    redacted_canonical_text: str | None
    received_at: datetime
    expires_at: datetime
    tombstoned_at: datetime | None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.payload_ref, str)
            or not self.payload_ref.startswith("payload:")
            or len(self.payload_ref) != len("payload:") + 64
        ):
            raise RetentionError("canonical_payload_ref_required")
        if not is_canonical_sha256_reference(self.payload_hash):
            raise RetentionError("canonical_payload_hash_required")
        try:
            received = ensure_utc(self.received_at)
            expires = ensure_utc(self.expires_at)
            tombstoned = (
                None if self.tombstoned_at is None else ensure_utc(self.tombstoned_at)
            )
        except (TypeError, ValueError):
            raise RetentionError("utc_retention_timestamp_required") from None
        if expires - received < MINIMUM_PAYLOAD_TTL:
            raise RetentionError("one_year_payload_ttl_required")
        if self.redacted_canonical_text is not None and not isinstance(
            self.redacted_canonical_text, str
        ):
            raise RetentionError("redacted_canonical_text_required")
        if tombstoned is None and self.redacted_canonical_text is None:
            raise RetentionError("payload_text_missing_before_tombstone")
        if tombstoned is not None and self.redacted_canonical_text is not None:
            raise RetentionError("tombstoned_payload_must_be_deleted")


class InMemoryPayloadRetentionStore:
    """Deterministic reference port for separately retained redacted payloads."""

    __slots__ = ("_payloads",)

    def __init__(self) -> None:
        self._payloads: dict[str, RetainedPayload] = {}

    def put(self, payload: RetainedPayload) -> None:
        if not isinstance(payload, RetainedPayload):
            raise RetentionError("retained_payload_required")
        if payload.payload_ref in self._payloads:
            raise RetentionError("duplicate_retained_payload")
        self._payloads[payload.payload_ref] = payload

    def get(self, payload_ref: str) -> RetainedPayload:
        try:
            return self._payloads[payload_ref]
        except KeyError:
            raise RetentionError("retained_payload_not_found") from None

    def due(self, now: datetime) -> tuple[RetainedPayload, ...]:
        try:
            current = ensure_utc(now)
        except (TypeError, ValueError):
            raise RetentionError("utc_retention_timestamp_required") from None
        return tuple(
            sorted(
                (
                    payload
                    for payload in self._payloads.values()
                    if payload.tombstoned_at is None and payload.expires_at <= current
                ),
                key=lambda payload: (payload.expires_at, payload.payload_ref),
            )
        )

    def tombstone(self, payload_ref: str, *, deleted_at: datetime) -> None:
        payload = self.get(payload_ref)
        self._payloads[payload_ref] = replace(
            payload,
            redacted_canonical_text=None,
            tombstoned_at=deleted_at,
        )


class TtlRetentionWorker:
    """Anchor first, then append deletion evidence and remove only payload text."""

    __slots__ = ("_anchors", "_chain", "_payloads", "_tombstones")

    def __init__(
        self,
        *,
        payloads: InMemoryPayloadRetentionStore,
        chain: AuditChain,
        tombstones: TombstoneCatalog,
        anchors: AnchorCoordinator,
    ) -> None:
        self._payloads = payloads
        self._chain = chain
        self._tombstones = tombstones
        self._anchors = anchors

    def expire_due(self, *, now: datetime) -> tuple[Tombstone, ...]:
        try:
            current = ensure_utc(now)
        except (TypeError, ValueError):
            raise RetentionError("utc_retention_timestamp_required") from None
        deleted: list[Tombstone] = []
        for payload in self._payloads.due(current):
            permit = self._anchors.confirm_before(
                AnchorAction.TTL_PAYLOAD_DELETE,
                confirmed_at=current,
            )
            self._anchors.require_current(permit, AnchorAction.TTL_PAYLOAD_DELETE)
            tombstone = self._tombstones.append(
                TombstoneDraft(
                    payload_ref=payload.payload_ref,
                    payload_hash=payload.payload_hash,
                    deletion_reason="ttl_expired",
                    deleted_at=current,
                )
            )
            self._chain.append_tombstone(tombstone, recorded_at=current)
            self._payloads.tombstone(payload.payload_ref, deleted_at=current)
            deleted.append(tombstone)
        return tuple(deleted)


class RetentionPolicyService:
    """Change audit retention only through an approval-bound self-audit event."""

    __slots__ = ("_emitter",)

    def __init__(self, emitter: CausalAuditEmitter) -> None:
        self._emitter = emitter

    def change_audit_retention(
        self,
        *,
        years: int,
        actor_ref: str,
        approval_hash: str,
        occurred_at: datetime,
    ) -> None:
        if (
            isinstance(years, bool)
            or not isinstance(years, int)
            or years < MINIMUM_AUDIT_RETENTION_YEARS
        ):
            raise RetentionError("seven_year_audit_retention_required")
        if not is_canonical_sha256_reference(approval_hash):
            raise RetentionError("retention_approval_hash_required")
        parent = (
            () if not self._emitter.chain.events else (self._emitter.chain.head,)
        )
        self._emitter.emit(
            event_type="audit.retention_changed",
            entity_ref=actor_ref,
            redacted_payload_ref=None,
            source_hash=None,
            causal_parent_refs=parent,
            evidence_refs=(approval_hash,),
            occurred_at=occurred_at,
            recorded_at=occurred_at,
        )
