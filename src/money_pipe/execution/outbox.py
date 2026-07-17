"""Durable outbox state, claim fencing, and a deterministic memory reference store."""

import asyncio
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc

_SAFE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,199}\Z")
_PAYLOAD_REF = re.compile(
    r"[a-z][a-z0-9_]{1,31}:"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)


class OutboxState(StrEnum):
    """Persisted outbox delivery state."""

    PENDING = "PENDING"
    CLAIMED = "CLAIMED"
    UNKNOWN_IN_FLIGHT = "UNKNOWN_IN_FLIGHT"
    ACKED = "ACKED"
    POISON = "POISON"


class OutboxKind(StrEnum):
    """External side effect represented by an outbox row."""

    GATE_ORDER = "GATE_ORDER"
    GATE_CANCEL = "GATE_CANCEL"
    TELEGRAM_SEND = "TELEGRAM_SEND"
    AUDIT_ANCHOR = "AUDIT_ANCHOR"


class OutboxError(ValueError):
    """Safe outbox failure with no caller-controlled data in its message."""

    code: str

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class DuplicateOutboxError(OutboxError):
    """An outbox ID or idempotency key already exists."""


class StaleClaimError(OutboxError):
    """A worker no longer owns the current fencing token."""


class OutboxNotFoundError(OutboxError):
    """The requested outbox row does not exist."""


class RepositoryUnavailableError(OutboxError):
    """The primary durable store could not commit an authority transition."""


@dataclass(frozen=True, slots=True)
class AuthorityEpochs:
    """Authority tuple copied to every intent and outbox row."""

    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int

    def __post_init__(self) -> None:
        if not is_canonical_sha256_reference(self.execution_attestation_id):
            raise OutboxError("canonical_attestation_id_required")
        for epoch in (self.live_epoch, self.risk_policy_epoch):
            if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
                raise OutboxError("nonnegative_authority_epoch_required")


@dataclass(frozen=True, slots=True)
class OutboxClaim:
    """Lease and monotonically increasing fencing token for one row."""

    outbox_id: str
    claim_owner: str
    fencing_token: int
    claim_until: datetime


@dataclass(frozen=True, slots=True)
class OutboxMessage:
    """Complete persisted state of one external side-effect request."""

    outbox_id: str
    intent_id: str
    idempotency_key: str
    kind: OutboxKind
    payload_ref: str
    exposure_increasing: bool
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    state: OutboxState
    claim_owner: str | None
    fencing_token: int
    claim_until: datetime | None
    attempt: int
    next_retry_at: datetime
    fixed_request_expiry: datetime | None
    created_at: datetime
    acked_at: datetime | None = None
    external_reference: str | None = None
    poison_reason: str | None = None

    def __post_init__(self) -> None:
        _require_uuid(self.outbox_id, "canonical_outbox_id_required")
        _require_uuid(self.intent_id, "canonical_intent_id_required")
        if (
            not isinstance(self.idempotency_key, str)
            or _SAFE_KEY.fullmatch(self.idempotency_key) is None
        ):
            raise OutboxError("safe_idempotency_key_required")
        if not isinstance(self.kind, OutboxKind) or not isinstance(self.state, OutboxState):
            raise OutboxError("closed_outbox_enum_required")
        if (
            not isinstance(self.payload_ref, str)
            or _PAYLOAD_REF.fullmatch(self.payload_ref) is None
        ):
            raise OutboxError("safe_payload_ref_required")
        if not isinstance(self.exposure_increasing, bool):
            raise OutboxError("boolean_exposure_flag_required")
        AuthorityEpochs(
            self.execution_attestation_id,
            self.live_epoch,
            self.risk_policy_epoch,
        )
        for counter in (self.fencing_token, self.attempt):
            if isinstance(counter, bool) or not isinstance(counter, int) or counter < 0:
                raise OutboxError("nonnegative_outbox_counter_required")
        for value in (
            self.next_retry_at,
            self.created_at,
            self.claim_until,
            self.fixed_request_expiry,
            self.acked_at,
        ):
            if value is not None:
                _require_utc(value)

    @property
    def authority(self) -> AuthorityEpochs:
        return AuthorityEpochs(
            self.execution_attestation_id,
            self.live_epoch,
            self.risk_policy_epoch,
        )

    @classmethod
    def pending(
        cls,
        *,
        outbox_id: str,
        intent_id: str,
        idempotency_key: str,
        kind: OutboxKind,
        payload_ref: str,
        exposure_increasing: bool,
        authority: AuthorityEpochs,
        created_at: datetime,
        next_retry_at: datetime,
    ) -> OutboxMessage:
        """Create an immutable, unclaimed message ready for durable insertion."""
        return cls(
            outbox_id=outbox_id,
            intent_id=intent_id,
            idempotency_key=idempotency_key,
            kind=kind,
            payload_ref=payload_ref,
            exposure_increasing=exposure_increasing,
            execution_attestation_id=authority.execution_attestation_id,
            live_epoch=authority.live_epoch,
            risk_policy_epoch=authority.risk_policy_epoch,
            state=OutboxState.PENDING,
            claim_owner=None,
            fencing_token=0,
            claim_until=None,
            attempt=0,
            next_retry_at=next_retry_at,
            fixed_request_expiry=None,
            created_at=created_at,
        )


class SendReceipt(Protocol):
    """Minimal sender result safe to persist after acknowledgement."""

    @property
    def external_reference(self) -> str: ...


class OutboxRepository(Protocol):
    """Durable transaction port polled by the single logical dispatcher."""

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None: ...

    async def prepare_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        current_authority: AuthorityEpochs,
        now: datetime,
        fixed_request_expiry: datetime,
    ) -> OutboxMessage | None: ...

    async def acknowledge(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None: ...


class InMemoryOutboxRepository:
    """Copy-on-replace reference store for deterministic fencing and chaos tests."""

    __slots__ = ("_lock", "_messages")

    def __init__(self, messages: Iterable[OutboxMessage] = ()) -> None:
        self._messages: dict[str, OutboxMessage] = {}
        seen_keys: set[str] = set()
        for message in messages:
            if message.outbox_id in self._messages or message.idempotency_key in seen_keys:
                raise DuplicateOutboxError("duplicate_outbox")
            self._messages[message.outbox_id] = message
            seen_keys.add(message.idempotency_key)
        self._lock = asyncio.Lock()

    async def enqueue(self, message: OutboxMessage) -> None:
        async with self._lock:
            if message.outbox_id in self._messages or any(
                item.idempotency_key == message.idempotency_key for item in self._messages.values()
            ):
                raise DuplicateOutboxError("duplicate_outbox")
            self._messages[message.outbox_id] = message

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        _require_safe_owner(owner)
        _require_utc(now)
        if lease <= timedelta(0):
            raise OutboxError("positive_claim_lease_required")
        async with self._lock:
            candidates = [
                item
                for item in self._messages.values()
                if (
                    (item.state is OutboxState.PENDING and item.next_retry_at <= now)
                    or (
                        item.state is OutboxState.CLAIMED
                        and item.claim_until is not None
                        and item.claim_until <= now
                    )
                )
            ]
            if not candidates:
                return None
            selected = min(candidates, key=lambda item: (item.created_at, item.outbox_id))
            claim_until = now + lease
            claimed = replace(
                selected,
                state=OutboxState.CLAIMED,
                claim_owner=owner,
                fencing_token=selected.fencing_token + 1,
                claim_until=claim_until,
                attempt=selected.attempt + 1,
            )
            self._messages[selected.outbox_id] = claimed
            return OutboxClaim(
                outbox_id=claimed.outbox_id,
                claim_owner=owner,
                fencing_token=claimed.fencing_token,
                claim_until=claim_until,
            )

    async def prepare_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        current_authority: AuthorityEpochs,
        now: datetime,
        fixed_request_expiry: datetime,
    ) -> OutboxMessage | None:
        _require_utc(now)
        _require_utc(fixed_request_expiry)
        if fixed_request_expiry <= now:
            raise OutboxError("future_request_expiry_required")
        async with self._lock:
            message = self._messages.get(claim.outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            _require_current_claim(message, claim, now)
            if message.exposure_increasing and message.authority != current_authority:
                poisoned = replace(
                    message,
                    state=OutboxState.POISON,
                    poison_reason="authority_epoch_mismatch",
                    claim_owner=None,
                    claim_until=None,
                )
                self._messages[message.outbox_id] = poisoned
                return None
            prepared = replace(
                message,
                state=OutboxState.UNKNOWN_IN_FLIGHT,
                fixed_request_expiry=fixed_request_expiry,
            )
            self._messages[message.outbox_id] = prepared
            return prepared

    async def try_prepare_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        current_authority: AuthorityEpochs,
        now: datetime,
        fixed_request_expiry: datetime,
    ) -> OutboxMessage | None:
        try:
            return await self.prepare_unknown_in_flight(
                claim,
                current_authority=current_authority,
                now=now,
                fixed_request_expiry=fixed_request_expiry,
            )
        except StaleClaimError:
            return None

    async def acknowledge(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None:
        _require_utc(now)
        async with self._lock:
            message = self._messages.get(claim.outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            if (
                message.state is not OutboxState.UNKNOWN_IN_FLIGHT
                or message.claim_owner != claim.claim_owner
                or message.fencing_token != claim.fencing_token
            ):
                raise StaleClaimError("stale_claim")
            self._messages[message.outbox_id] = replace(
                message,
                state=OutboxState.ACKED,
                acked_at=now,
                external_reference=result.external_reference,
            )

    async def get(self, outbox_id: str) -> OutboxMessage:
        async with self._lock:
            message = self._messages.get(outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            return message


def _require_current_claim(message: OutboxMessage, claim: OutboxClaim, now: datetime) -> None:
    if (
        message.state is not OutboxState.CLAIMED
        or message.claim_owner != claim.claim_owner
        or message.fencing_token != claim.fencing_token
        or message.claim_until is None
        or message.claim_until <= now
    ):
        raise StaleClaimError("stale_claim")


def _require_uuid(value: str, code: str) -> None:
    try:
        valid = isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        valid = False
    if not valid:
        raise OutboxError(code)


def _require_safe_owner(owner: str) -> None:
    if not isinstance(owner, str) or _SAFE_KEY.fullmatch(owner) is None:
        raise OutboxError("safe_claim_owner_required")


def _require_utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except TypeError, ValueError:
        raise OutboxError("utc_datetime_required") from None
