"""Durable outbox state, claim fencing, and a deterministic memory reference store."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator
from collections.abc import Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import AsyncContextManager, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc
from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    require_order_authority,
)
from money_pipe.execution.gate_result import (
    GateOrderDisposition,
    GateOrderResult,
    GateVenueState,
    VenueOrderState,
)
from money_pipe.execution.execution_control import (
    ExecutionAccount,
    ExecutionControl,
    ExecutionControlState,
    ExecutionIncident,
    pause_new_exposure,
)

_SAFE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,199}\Z")
_PAYLOAD_REF = re.compile(
    r"[a-z][a-z0-9_]{1,31}:"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
_POISON_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
SAFE_PROTECTION_POISON_REASONS = frozenset(
    {
        "position_closed_before_send",
        "stale_target_revision",
        "stop_superseded_before_send",
        "superseded_before_send",
        "target_revision_superseded",
        "unsafe_protection_order",
    }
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
    exchange_order_id: str | None = None
    submission_sequence: int = 0
    request_started_at: datetime | None = None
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
        if self.exchange_order_id is not None:
            _require_uuid(
                self.exchange_order_id,
                "canonical_exchange_order_id_required",
            )
        AuthorityEpochs(
            self.execution_attestation_id,
            self.live_epoch,
            self.risk_policy_epoch,
        )
        for counter in (self.fencing_token, self.attempt):
            if isinstance(counter, bool) or not isinstance(counter, int) or counter < 0:
                raise OutboxError("nonnegative_outbox_counter_required")
        if (
            isinstance(self.submission_sequence, bool)
            or not isinstance(self.submission_sequence, int)
            or self.submission_sequence < 0
        ):
            raise OutboxError("nonnegative_submission_sequence_required")
        for value in (
            self.next_retry_at,
            self.created_at,
            self.claim_until,
            self.fixed_request_expiry,
            self.request_started_at,
            self.acked_at,
        ):
            if value is not None:
                _require_utc(value)
        if self.poison_reason is not None and (
            not isinstance(self.poison_reason, str)
            or _POISON_REASON.fullmatch(self.poison_reason) is None
        ):
            raise OutboxError("safe_poison_reason_required")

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
        exchange_order_id: str | None = None,
        submission_sequence: int = 0,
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
            exchange_order_id=exchange_order_id,
            submission_sequence=submission_sequence,
            request_started_at=None,
        )


class SendReceipt(Protocol):
    """Minimal sender result safe to persist after acknowledgement."""

    @property
    def external_reference(self) -> str: ...


class LockedSendFence(Protocol):
    """Account lock and transaction held across one external submission."""

    message: OutboxMessage
    account: ExecutionAccount
    control: ExecutionControl

    async def mark_submission_unknown(
        self,
        *,
        reason: str,
        occurred_at: datetime,
    ) -> None: ...


class ReconciliationScheduler(Protocol):
    async def schedule(
        self,
        exchange_order_id: str,
        *,
        next_poll_at: datetime,
    ) -> None: ...


class OutboxRepository(Protocol):
    """Durable transaction port polled by the single logical dispatcher."""

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None: ...

    async def claim_unknown_in_flight(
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

    async def verify_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
    ) -> bool: ...

    def hold_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
        capability: OrderAuthorityCapability,
    ) -> AsyncContextManager[LockedSendFence | None]: ...

    async def record_submission_unknown(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        occurred_at: datetime,
        capability: OrderAuthorityCapability,
    ) -> None: ...

    async def acknowledge(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None: ...

    async def reject_definitively(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None: ...

    async def poison_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        now: datetime,
    ) -> None: ...

    async def get(self, outbox_id: str) -> OutboxMessage: ...


class _InMemoryLockedSendFence:
    __slots__ = ("_repository", "account", "control", "message")

    def __init__(
        self,
        repository: InMemoryOutboxRepository,
        *,
        message: OutboxMessage,
        account: ExecutionAccount,
        control: ExecutionControl,
    ) -> None:
        self._repository = repository
        self.message = message
        self.account = account
        self.control = control

    async def mark_submission_unknown(
        self,
        *,
        reason: str,
        occurred_at: datetime,
    ) -> None:
        self.control = self._repository._record_submission_unknown_locked(
            self.message,
            reason=reason,
            occurred_at=occurred_at,
        )


class InMemoryOutboxRepository:
    """Copy-on-replace reference store for deterministic fencing and chaos tests."""

    __slots__ = (
        "_controls",
        "_incidents",
        "_lock",
        "_messages",
        "_reconciliation_scheduler",
    )

    def __init__(
        self,
        messages: Iterable[OutboxMessage] = (),
        *,
        reconciliation_scheduler: ReconciliationScheduler | None = None,
    ) -> None:
        self._messages: dict[str, OutboxMessage] = {}
        self._controls: dict[ExecutionAccount, ExecutionControl] = {}
        self._incidents: dict[tuple[ExecutionAccount, str, str], ExecutionIncident] = {}
        self._reconciliation_scheduler = reconciliation_scheduler
        seen_keys: set[str] = set()
        for message in messages:
            if message.outbox_id in self._messages or message.idempotency_key in seen_keys:
                raise DuplicateOutboxError("duplicate_outbox")
            self._messages[message.outbox_id] = message
            seen_keys.add(message.idempotency_key)
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def hold_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
        capability: OrderAuthorityCapability,
    ) -> AsyncIterator[LockedSendFence | None]:
        """Hold the account/reference lock through the external POST."""
        require_order_authority(capability)
        _require_utc(now)
        await self._lock.acquire()
        try:
            message = self._messages.get(claim.outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            if not _send_fence_is_live(message, claim, now):
                yield None
                return
            account = _execution_account(message)
            control = self._control_for_message_locked(message)
            if (
                message.exposure_increasing
                and message.authority != expected_authority
            ):
                self._poison_current_and_later(
                    message,
                    reason="authority_epoch_mismatch",
                )
                yield None
                return
            if message.exposure_increasing and (
                control.authority != expected_authority
                or not control.allows_new_exposure
            ):
                yield None
                return
            yield _InMemoryLockedSendFence(
                self,
                message=message,
                account=account,
                control=control,
            )
        finally:
            self._lock.release()

    async def record_submission_unknown(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        occurred_at: datetime,
        capability: OrderAuthorityCapability,
    ) -> None:
        """Idempotent fallback when the session-held incident write is uncertain."""
        require_order_authority(capability)
        async with self._lock:
            message = self._messages.get(claim.outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            self._record_submission_unknown_locked(
                message,
                reason=reason,
                occurred_at=occurred_at,
            )

    async def execution_control_for(self, intent_id: str) -> ExecutionControl:
        async with self._lock:
            message = next(
                (
                    item
                    for item in self._messages.values()
                    if item.intent_id == intent_id
                ),
                None,
            )
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            account = _execution_account(message)
            control = self._controls.get(account)
            if control is None:
                raise OutboxError("execution_control_not_initialized")
            return control

    async def open_incident_for(self, intent_id: str) -> ExecutionIncident | None:
        async with self._lock:
            message = next(
                (
                    item
                    for item in self._messages.values()
                    if item.intent_id == intent_id
                ),
                None,
            )
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            account = _execution_account(message)
            return next(
                (
                    incident
                    for (candidate, _, _), incident in self._incidents.items()
                    if candidate == account and incident.state == "OPEN"
                ),
                None,
            )

    def _control_for_message_locked(self, message: OutboxMessage) -> ExecutionControl:
        account = _execution_account(message)
        control = self._controls.get(account)
        if control is None:
            control = ExecutionControl(
                account=account,
                state=ExecutionControlState.RUNNING,
                live_state="LOCKED",
                authority=message.authority,
                incident_epoch=0,
                reason="initialized",
                version=0,
                updated_at=message.created_at,
            )
            self._controls[account] = control
        return control

    def _record_submission_unknown_locked(
        self,
        message: OutboxMessage,
        *,
        reason: str,
        occurred_at: datetime,
    ) -> ExecutionControl:
        if not isinstance(reason, str) or _POISON_REASON.fullmatch(reason) is None:
            raise OutboxError("safe_incident_reason_required")
        occurred = ensure_utc(occurred_at)
        control = self._control_for_message_locked(message)
        correlation_ref = "sha256:" + hashlib.sha256(
            f"outbox:{message.outbox_id}".encode("ascii")
        ).hexdigest()
        key = (control.account, correlation_ref, reason)
        if key in self._incidents:
            return control
        paused = pause_new_exposure(
            control,
            reason=reason,
            occurred_at=occurred,
        )
        incident_id = str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:execution-incident:"
                f"{control.account.environment}:{control.account.hashed_account}:"
                f"{correlation_ref}:{reason}",
            )
        )
        self._controls[control.account] = paused
        self._incidents[key] = ExecutionIncident(
            incident_id=incident_id,
            account=control.account,
            correlation_ref=correlation_ref,
            reason=reason,
            state="OPEN",
            opened_at=occurred,
        )
        return paused

    async def enqueue(
        self,
        message: OutboxMessage,
        *,
        capability: OrderAuthorityCapability,
    ) -> None:
        require_order_authority(capability)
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
                and self._predecessors_acked(item)
            ]
            if not candidates:
                return None
            selected = min(
                candidates,
                key=lambda item: (
                    _claim_priority(item),
                    item.created_at,
                    item.intent_id,
                    item.submission_sequence,
                    item.outbox_id,
                ),
            )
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

    async def claim_unknown_in_flight(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        """Fence one expired unknown row for read-only venue reconciliation."""
        _require_safe_owner(owner)
        _require_utc(now)
        if lease <= timedelta(0):
            raise OutboxError("positive_claim_lease_required")
        async with self._lock:
            candidates = [
                item
                for item in self._messages.values()
                if item.state is OutboxState.UNKNOWN_IN_FLIGHT
                and item.fixed_request_expiry is not None
                and item.fixed_request_expiry <= now
                and (item.claim_until is None or item.claim_until <= now)
            ]
            if not candidates:
                return None
            selected = min(candidates, key=lambda item: (item.created_at, item.outbox_id))
            claim_until = now + lease
            claimed = replace(
                selected,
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
                self._poison_current_and_later(
                    message,
                    reason="authority_epoch_mismatch",
                )
                return None
            prepared = replace(
                message,
                state=OutboxState.UNKNOWN_IN_FLIGHT,
                fixed_request_expiry=fixed_request_expiry,
                request_started_at=now,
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

    async def verify_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
    ) -> bool:
        """Atomically validate the last durable fence before external I/O."""
        _require_utc(now)
        async with self._lock:
            message = self._messages.get(claim.outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            if (
                message.state is not OutboxState.UNKNOWN_IN_FLIGHT
                or message.claim_owner != claim.claim_owner
                or message.fencing_token != claim.fencing_token
                or message.claim_until is None
                or message.claim_until <= now
                or message.fixed_request_expiry is None
                or message.fixed_request_expiry <= now
            ):
                return False
            if (
                message.exposure_increasing
                and message.authority != expected_authority
            ):
                self._poison_current_and_later(
                    message,
                    reason="authority_epoch_mismatch",
                )
                return False
            return True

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
            gate_result = getattr(result, "gate_order_result", None)
            if (
                self._reconciliation_scheduler is not None
                and isinstance(gate_result, GateOrderResult)
                and _requires_reconciliation(gate_result)
            ):
                await self._reconciliation_scheduler.schedule(
                    gate_result.exchange_order_id,
                    next_poll_at=now,
                )

    async def reject_definitively(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None:
        """Record a proven rejection and atomically poison every later Gate leg."""
        _require_utc(now)
        async with self._lock:
            message = self._messages.get(claim.outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            _require_unknown_claim(message, claim)
            gate_result = getattr(result, "gate_order_result", None)
            if not isinstance(gate_result, GateOrderResult):
                raise OutboxError("gate_order_result_required")
            if gate_result.disposition is not GateOrderDisposition.REJECTED:
                raise OutboxError("rejected_gate_result_required")
            if (
                message.kind is not OutboxKind.GATE_ORDER
                or message.exchange_order_id is None
                or gate_result.exchange_order_id != message.exchange_order_id
                or result.external_reference != gate_result.result_hash
            ):
                raise OutboxError("gate_result_binding_mismatch")
            later = tuple(
                sibling
                for sibling in self._messages.values()
                if sibling.kind is OutboxKind.GATE_ORDER
                and message.exposure_increasing
                and sibling.exposure_increasing
                and sibling.intent_id == message.intent_id
                and sibling.submission_sequence > message.submission_sequence
            )
            if any(
                sibling.state in (OutboxState.UNKNOWN_IN_FLIGHT, OutboxState.ACKED)
                for sibling in later
            ):
                raise OutboxError("later_gate_submission_already_exposed")
            self._messages[message.outbox_id] = replace(
                message,
                state=OutboxState.ACKED,
                acked_at=now,
                external_reference=result.external_reference,
            )
            for sibling in later:
                self._messages[sibling.outbox_id] = replace(
                    sibling,
                    state=OutboxState.POISON,
                    poison_reason="sibling_gate_rejected",
                    claim_owner=None,
                    claim_until=None,
                )

    async def poison_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        _require_utc(now)
        if not isinstance(reason, str) or _POISON_REASON.fullmatch(reason) is None:
            raise OutboxError("safe_poison_reason_required")
        async with self._lock:
            message = self._messages.get(claim.outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            _require_unknown_claim(message, claim)
            self._poison_current_and_later(
                message,
                reason=reason,
            )

    async def get(self, outbox_id: str) -> OutboxMessage:
        async with self._lock:
            message = self._messages.get(outbox_id)
            if message is None:
                raise OutboxNotFoundError("outbox_not_found")
            return message

    def _predecessors_acked(self, candidate: OutboxMessage) -> bool:
        if candidate.kind is not OutboxKind.GATE_ORDER:
            return True
        return not any(
            item.kind is OutboxKind.GATE_ORDER
            and item.intent_id == candidate.intent_id
            and item.submission_sequence < candidate.submission_sequence
            and item.exposure_increasing is candidate.exposure_increasing
            and (
                item.state is not OutboxState.ACKED
                if candidate.exposure_increasing
                else not _safe_protection_predecessor_terminal(item)
            )
            for item in self._messages.values()
        )

    def _poison_current_and_later(
        self,
        message: OutboxMessage,
        *,
        reason: str,
    ) -> None:
        later = tuple(
            sibling
            for sibling in self._messages.values()
            if sibling.kind is OutboxKind.GATE_ORDER
            and message.exposure_increasing
            and sibling.exposure_increasing
            and sibling.intent_id == message.intent_id
            and sibling.submission_sequence > message.submission_sequence
        )
        if any(
            sibling.state in (OutboxState.UNKNOWN_IN_FLIGHT, OutboxState.ACKED)
            for sibling in later
        ):
            raise OutboxError("later_gate_submission_already_exposed")
        self._messages[message.outbox_id] = replace(
            message,
            state=OutboxState.POISON,
            poison_reason=reason,
            claim_owner=None,
            claim_until=None,
        )
        for sibling in later:
            self._messages[sibling.outbox_id] = replace(
                sibling,
                state=OutboxState.POISON,
                poison_reason="sibling_gate_blocked",
                claim_owner=None,
                claim_until=None,
            )


def _safe_protection_predecessor_terminal(message: OutboxMessage) -> bool:
    return message.state is OutboxState.ACKED or (
        message.state is OutboxState.POISON
        and message.poison_reason is not None
        and (
            message.poison_reason in SAFE_PROTECTION_POISON_REASONS
            or message.poison_reason.startswith("pre_send_")
        )
    )


def _claim_priority(message: OutboxMessage) -> int:
    if message.kind is OutboxKind.GATE_CANCEL:
        return 0
    if (
        message.kind is OutboxKind.GATE_ORDER
        and not message.exposure_increasing
    ):
        return 0
    return 1


def _require_current_claim(message: OutboxMessage, claim: OutboxClaim, now: datetime) -> None:
    if (
        message.state is not OutboxState.CLAIMED
        or message.claim_owner != claim.claim_owner
        or message.fencing_token != claim.fencing_token
        or message.claim_until is None
        or message.claim_until <= now
    ):
        raise StaleClaimError("stale_claim")


def _send_fence_is_live(
    message: OutboxMessage,
    claim: OutboxClaim,
    now: datetime,
) -> bool:
    return (
        message.state is OutboxState.UNKNOWN_IN_FLIGHT
        and message.claim_owner == claim.claim_owner
        and message.fencing_token == claim.fencing_token
        and message.claim_until is not None
        and message.claim_until > now
        and message.fixed_request_expiry is not None
        and message.fixed_request_expiry > now
    )


def _execution_account(message: OutboxMessage) -> ExecutionAccount:
    account_hash = "sha256:" + hashlib.sha256(
        f"intent-account:{message.intent_id}".encode("ascii")
    ).hexdigest()
    return ExecutionAccount(environment="TESTNET", hashed_account=account_hash)


def _requires_reconciliation(result: GateOrderResult) -> bool:
    return result.venue_state in {
        GateVenueState.SUBMITTED,
        GateVenueState.ORDER_OPEN,
        VenueOrderState.SUBMISSION_UNKNOWN,
        VenueOrderState.WORKING,
        VenueOrderState.PARTIALLY_FILLED,
    }


def _require_unknown_claim(message: OutboxMessage, claim: OutboxClaim) -> None:
    if (
        message.state is not OutboxState.UNKNOWN_IN_FLIGHT
        or message.claim_owner != claim.claim_owner
        or message.fencing_token != claim.fencing_token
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
