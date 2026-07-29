"""Atomic intent/outbox unit of work and fenced PostgreSQL outbox repository."""

import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from money_pipe.audit.models import AuditEventDraft
from money_pipe.config import Environment, is_canonical_sha256_reference
from money_pipe.domain.values import canonical_decimal_text, decimal_from, ensure_utc
from money_pipe.domain.enums import (
    MarketType,
    OrderLegType,
    OrderSide,
    PositionDirection,
    SubmissionAction,
    VenueQuantityUnit,
)
from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    require_order_authority,
)
from money_pipe.execution.gate_result import (
    GateAuthoritativeOrderSnapshot,
    GateCostKind,
    GateOrderDisposition,
    GateOrderResult,
    GateSubmissionOutcome,
    GateVenueState,
    NormalizedGateFill,
    VenueOrderState,
)
from money_pipe.execution.identity import (
    LogicalSubmission,
    LogicalSubmissionRegistry,
)
from money_pipe.execution.execution_control import (
    ExecutionAccount,
    ExecutionControl,
    ExecutionControlState,
    latch_critical,
    pause_new_exposure,
)
from money_pipe.execution.gate_sender import (
    ManualGateLeg,
    PersistedGateMutation,
    VerifiedManualGatePlan,
    build_manual_gate_plan,
)
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    OutboxClaim,
    OutboxKind,
    OutboxMessage,
    OutboxNotFoundError,
    OutboxState,
    LockedSendFence,
    RepositoryUnavailableError,
    SAFE_PROTECTION_POISON_REASONS,
    SendReceipt,
    StaleClaimError,
)
from money_pipe.execution.pre_send import ManualPreSendEnvelope, PreSendError
from money_pipe.execution.protection import (
    ProtectionCoordinator,
    ProtectionPlan,
    ProtectionSnapshot,
)
from money_pipe.execution.reconciliation import (
    ReconciliationClaim,
    ReconciliationContext,
    ReconciliationMergeResult,
    StaleReconciliationClaimError,
)
from money_pipe.exchange.gate.position_receipt import (
    GatePositionReceipt,
    GatePositionReceiptAuthorityError,
    GatePositionReceiptVerifier,
)
from money_pipe.persistence.audit import SqlAlchemyAuditWriter
from money_pipe.persistence.models import (
    ACTIVE_INTENT_STATES,
    AuditEventRow,
    ExchangeOrderRow,
    ExchangeOrderUpdateRow,
    ExecutionControlRow,
    ExecutionIncidentRow,
    ExitAttemptRow,
    FillRow,
    GatePositionReceiptApplicationRow,
    ManualOrderPayloadRow,
    OrderIntentRow,
    OrderLegRow,
    OrderReconciliationRow,
    OutboxMessageRow,
    OwnedQuantityLedgerRow,
    ProtectionGenerationRow,
    RiskReservationRow,
)
from money_pipe.risk.policy import ManualRiskPolicy, RiskRequest, RiskSnapshot

_SAFE_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_AUDIT_WRITER = SqlAlchemyAuditWriter()
_TARGET_TERMINAL_STATES = frozenset(
    {
        VenueOrderState.FILLED.value,
        VenueOrderState.CANCELLED.value,
        VenueOrderState.FAILED.value,
        VenueOrderState.LIQUIDATED.value,
        VenueOrderState.AUTO_DELEVERAGED.value,
    }
)
_TARGET_ACTIVE_ORDER_STATES = frozenset(
    {
        VenueOrderState.WORKING.value,
        VenueOrderState.PARTIALLY_FILLED.value,
        VenueOrderState.FILLED.value,
    }
)
_TARGET_REBUILD_BLOCKED_INTENT_STATES = frozenset(
    {
        "CANCELLED",
        "COMPLETED",
        "EXITING",
        "FAILED",
        "LATCHED_CRITICAL",
        "PAUSED",
    }
)


class PersistenceContractError(ValueError):
    """Reject a non-atomic or authority-inconsistent persistence request."""


class OrderEvidenceSource(StrEnum):
    """Closed provenance for a merged Gate order observation."""

    POST_RESPONSE = "POST_RESPONSE"
    AUTHORITATIVE_READ = "AUTHORITATIVE_READ"


@dataclass(frozen=True, slots=True)
class OrderMergeResult:
    """Atomic result shared by direct POST evidence and reconciliation reads."""

    exchange_order_id: str
    venue_state: VenueOrderState
    result_hash: str
    new_fill_ids: tuple[str, ...]
    authoritative_owned_quantity: Decimal
    protection_generation: int | None


@dataclass(frozen=True, slots=True)
class TargetPositionReceiptMergeResult:
    """Outcome of one sequence-fenced authoritative position receipt merge."""

    receipt_hash: str
    source_sequence: int
    venue_position_quantity: Decimal
    target_revision: int
    applied: bool
    duplicate: bool
    rebuilt: bool


@dataclass(frozen=True, slots=True)
class OrderIntentRecord:
    """Minimum immutable intent state required before any external submission."""

    intent_id: str
    correlation_id: str
    source_type: str
    environment: str
    hashed_account: str
    market_type: str
    symbol: str
    base_asset: str | None
    direction: str
    budget_usdt: str
    planned_loss: str
    risk_policy_id: str
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    created_at: datetime
    strategy_version_id: str | None = None
    dataset_snapshot_id: str | None = None
    state: str = "PERSISTED"

    @property
    def authority(self) -> AuthorityEpochs:
        return AuthorityEpochs(
            self.execution_attestation_id,
            self.live_epoch,
            self.risk_policy_epoch,
        )


class UnitOfWork:  # pragma: no cover - exercised by the PostgreSQL 18 integration lane
    """Persist one intent mutation and its outbox message in one transaction."""

    __slots__ = ("_sessions",)

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def save_intent_with_outbox(
        self,
        intent: OrderIntentRecord,
        message: OutboxMessage | tuple[OutboxMessage, ...],
        envelope: ManualPreSendEnvelope,
        *,
        capability: OrderAuthorityCapability,
    ) -> None:
        """Lock account risk and atomically persist the complete manual command."""
        require_order_authority(capability)
        messages, plan = _validated_manual_gate_plan(intent, message, envelope)
        async with self._sessions() as session, session.begin():
            await _save_intent_with_outbox_in_session(
                session,
                intent=intent,
                messages=messages,
                plan=plan,
                envelope=envelope,
            )


async def _save_intent_with_outbox_in_session(
    session: AsyncSession,
    *,
    intent: OrderIntentRecord,
    messages: tuple[OutboxMessage, ...],
    plan: VerifiedManualGatePlan,
    envelope: ManualPreSendEnvelope,
) -> None:
    """Persist a complete manual command in the transaction owned by the caller."""
    await session.execute(
        select(
            func.pg_advisory_xact_lock(
                _account_lock_key(
                    envelope.environment.value,
                    envelope.hashed_account,
                )
            )
        )
    )
    reserved_exposure = tuple(
        await session.scalars(
            select(RiskReservationRow)
            .where(
                RiskReservationRow.environment == envelope.environment.value,
                RiskReservationRow.hashed_account == envelope.hashed_account,
                RiskReservationRow.state.in_(("ACTIVE", "SUBMITTED")),
            )
            .with_for_update()
        )
    )
    combined = _snapshot_with_reserved_exposure(
        envelope.initial_risk_snapshot,
        reserved_exposure,
    )
    if not ManualRiskPolicy().evaluate(envelope.risk_request, combined).allowed:
        raise PersistenceContractError("risk_reservation_rejected")
    control = await session.scalar(
        select(ExecutionControlRow)
        .where(
            ExecutionControlRow.environment == envelope.environment.value,
            ExecutionControlRow.hashed_account == envelope.hashed_account,
        )
        .with_for_update()
    )
    expected_live_state = "LOCKED" if envelope.live_locked else "UNLOCKED"
    if control is None:
        session.add(
            _execution_control_row(
                envelope,
                live_state=expected_live_state,
            )
        )
    elif (
        control.execution_attestation_id
        != envelope.authority.execution_attestation_id
        or control.live_epoch != envelope.authority.live_epoch
        or control.risk_policy_epoch != envelope.authority.risk_policy_epoch
        or control.live_state != expected_live_state
    ):
        raise PersistenceContractError("execution_control_authority_mismatch")
    session.add(_intent_row(intent))
    session.add(_payload_row(intent, envelope))
    session.add(_reservation_row(intent, envelope))
    for gate_leg, outbox in zip(plan.legs, messages, strict=True):
        leg_id = _manual_leg_id(gate_leg)
        exchange_order_id = _manual_exchange_order_id(gate_leg)
        session.add(_order_leg_row(intent, gate_leg, leg_id=leg_id))
        session.add(
            _exchange_order_row(
                intent,
                gate_leg,
                exchange_order_id=exchange_order_id,
                leg_id=leg_id,
            )
        )
        session.add(_outbox_row(outbox))


class SqlAlchemyPreSendPayloadStore:  # pragma: no cover - PostgreSQL integration lane
    """Load and cryptographically verify one canonical pre-send envelope."""

    __slots__ = ("_sessions",)

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get(self, payload_ref: str) -> ManualPreSendEnvelope | None:
        try:
            async with self._sessions() as session:
                row = await session.get(ManualOrderPayloadRow, payload_ref)
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None
        if row is None:
            return None
        envelope = _verified_payload_envelope(row)
        if row.payload_ref != payload_ref:
            raise PersistenceContractError("persisted_payload_corrupt")
        return envelope

    async def get_mutation(
        self,
        exchange_order_id: str,
    ) -> PersistedGateMutation | None:
        """Restore one exact protection identity without deriving it from entry order."""
        try:
            async with self._sessions() as session:
                order = await session.get(ExchangeOrderRow, exchange_order_id)
                if order is None:
                    return None
                intent = await session.get(OrderIntentRow, order.intent_id)
                payload = await session.scalar(
                    select(ManualOrderPayloadRow).where(
                        ManualOrderPayloadRow.intent_id == order.intent_id
                    )
                )
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None
        if intent is None or payload is None:
            raise PersistenceContractError("persisted_gate_mutation_corrupt")
        return _persisted_gate_mutation(order, intent=intent, payload=payload)


class SqlAlchemyReservationValidator:  # pragma: no cover - PostgreSQL integration lane
    """Lock and validate the exact still-active reservation before submission."""

    __slots__ = ("_sessions",)

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def validate(
        self,
        *,
        reservation_id: str,
        preview_id: str,
        request: RiskRequest,
        snapshot: RiskSnapshot,
    ) -> bool:
        try:
            async with self._sessions() as session, session.begin():
                row = await session.get(
                    RiskReservationRow,
                    reservation_id,
                    with_for_update=True,
                )
                if row is None:
                    return False
                payload = await session.scalar(
                    select(ManualOrderPayloadRow).where(
                        ManualOrderPayloadRow.intent_id == row.intent_id
                    )
                )
                if payload is None:
                    return False
                try:
                    envelope = _verified_payload_envelope(payload)
                except PersistenceContractError:
                    return False
                exact = _reservation_matches(
                    row,
                    reservation_id,
                    preview_id,
                    request,
                    envelope,
                )
                return exact and ManualRiskPolicy().evaluate(request, snapshot).allowed
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None


class _SqlAlchemyLockedSendFence:
    __slots__ = (
        "_control_row",
        "_message_row",
        "_session",
        "account",
        "control",
        "message",
    )

    def __init__(
        self,
        session: AsyncSession,
        *,
        message_row: OutboxMessageRow,
        control_row: ExecutionControlRow,
    ) -> None:
        self._session = session
        self._message_row = message_row
        self._control_row = control_row
        self.message = _message_from_row(message_row)
        self.account = ExecutionAccount(
            environment=control_row.environment,
            hashed_account=control_row.hashed_account,
        )
        self.control = _control_from_row(control_row)

    async def mark_submission_unknown(
        self,
        *,
        reason: str,
        occurred_at: datetime,
    ) -> None:
        await _record_submission_unknown_in_session(
            self._session,
            outbox=self._message_row,
            control=self._control_row,
            reason=reason,
            occurred_at=occurred_at,
        )
        self.control = _control_from_row(self._control_row)


class SqlAlchemyOutboxRepository:  # pragma: no cover - PostgreSQL 18 integration lane
    """PostgreSQL row-lock implementation of the dispatcher repository port."""

    __slots__ = ("_sessions",)

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        _require_utc(now)
        if lease <= timedelta(0):
            raise PersistenceContractError("positive_claim_lease_required")
        try:
            async with self._sessions() as session, session.begin():
                await _resume_one_target_replacement(session, now=now)
                predecessor = aliased(OutboxMessageRow)
                entry_predecessors_acked = ~exists(
                    select(1).where(
                        predecessor.intent_id == OutboxMessageRow.intent_id,
                        predecessor.kind == OutboxKind.GATE_ORDER.value,
                        predecessor.exposure_increasing.is_(True),
                        predecessor.submission_sequence
                        < OutboxMessageRow.submission_sequence,
                        predecessor.state != OutboxState.ACKED.value,
                    )
                )
                protection_predecessors_terminal = ~exists(
                    select(1).where(
                        predecessor.intent_id == OutboxMessageRow.intent_id,
                        predecessor.kind == OutboxKind.GATE_ORDER.value,
                        predecessor.exposure_increasing.is_(False),
                        predecessor.submission_sequence
                        < OutboxMessageRow.submission_sequence,
                        predecessor.state != OutboxState.ACKED.value,
                        or_(
                            predecessor.state != OutboxState.POISON.value,
                            predecessor.poison_reason.is_(None),
                            and_(
                                predecessor.poison_reason.notin_(
                                    tuple(SAFE_PROTECTION_POISON_REASONS)
                                ),
                                predecessor.poison_reason.not_like("pre_send_%"),
                            ),
                        ),
                    )
                )
                predecessors_clear = or_(
                    OutboxMessageRow.kind != OutboxKind.GATE_ORDER.value,
                    and_(
                        OutboxMessageRow.exposure_increasing.is_(True),
                        entry_predecessors_acked,
                    ),
                    and_(
                        OutboxMessageRow.exposure_increasing.is_(False),
                        protection_predecessors_terminal,
                    ),
                )
                statement = (
                    select(OutboxMessageRow)
                    .where(
                        or_(
                            and_(
                                OutboxMessageRow.state == OutboxState.PENDING.value,
                                OutboxMessageRow.next_retry_at <= now,
                            ),
                            and_(
                                OutboxMessageRow.state == OutboxState.CLAIMED.value,
                                OutboxMessageRow.claim_until.is_not(None),
                                OutboxMessageRow.claim_until <= now,
                            ),
                        ),
                        predecessors_clear,
                    )
                    .order_by(
                        case(
                            (
                                or_(
                                    OutboxMessageRow.kind
                                    == OutboxKind.GATE_CANCEL.value,
                                    and_(
                                        OutboxMessageRow.kind
                                        == OutboxKind.GATE_ORDER.value,
                                        OutboxMessageRow.exposure_increasing.is_(
                                            False
                                        ),
                                    ),
                                ),
                                0,
                            ),
                            else_=1,
                        ),
                        OutboxMessageRow.created_at,
                        OutboxMessageRow.intent_id,
                        OutboxMessageRow.submission_sequence,
                        OutboxMessageRow.outbox_id,
                    )
                    .with_for_update(skip_locked=True)
                    .limit(1)
                )
                row = await session.scalar(statement)
                if row is None:
                    return None
                row.state = OutboxState.CLAIMED.value
                row.claim_owner = owner
                row.fencing_token += 1
                row.claim_until = now + lease
                row.attempt += 1
                await session.flush()
                return OutboxClaim(
                    outbox_id=row.outbox_id,
                    claim_owner=owner,
                    fencing_token=row.fencing_token,
                    claim_until=row.claim_until,
                )
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def claim_unknown_in_flight(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        """Fence an expired unknown row for read-only reconciliation only."""
        _require_utc(now)
        if lease <= timedelta(0):
            raise PersistenceContractError("positive_claim_lease_required")
        try:
            async with self._sessions() as session, session.begin():
                statement = (
                    select(OutboxMessageRow)
                    .where(
                        OutboxMessageRow.state == OutboxState.UNKNOWN_IN_FLIGHT.value,
                        OutboxMessageRow.fixed_request_expiry.is_not(None),
                        OutboxMessageRow.fixed_request_expiry <= now,
                        or_(
                            OutboxMessageRow.claim_until.is_(None),
                            OutboxMessageRow.claim_until <= now,
                        ),
                    )
                    .order_by(OutboxMessageRow.created_at, OutboxMessageRow.outbox_id)
                    .with_for_update(skip_locked=True)
                    .limit(1)
                )
                row = await session.scalar(statement)
                if row is None:
                    return None
                row.claim_owner = owner
                row.fencing_token += 1
                row.claim_until = now + lease
                row.attempt += 1
                await session.flush()
                return OutboxClaim(
                    outbox_id=row.outbox_id,
                    claim_owner=owner,
                    fencing_token=row.fencing_token,
                    claim_until=row.claim_until,
                )
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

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
            raise PersistenceContractError("future_request_expiry_required")
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(OutboxMessageRow, claim.outbox_id)
                if seed is None:
                    raise OutboxNotFoundError("outbox_not_found")
                await _lock_account_for_intent(session, seed.intent_id)
                row = await session.get(
                    OutboxMessageRow,
                    claim.outbox_id,
                    with_for_update=True,
                )
                if row is None:
                    raise OutboxNotFoundError("outbox_not_found")
                _require_row_claim(row, claim, now)
                if row.exposure_increasing and _row_authority(row) != current_authority:
                    await _poison_exposure_attempt(
                        session,
                        row,
                        reason="authority_epoch_mismatch",
                        now=now,
                    )
                    await session.flush()
                    return None
                row.state = OutboxState.UNKNOWN_IN_FLIGHT.value
                row.fixed_request_expiry = fixed_request_expiry
                row.request_started_at = now
                await _mark_linked_submission_unknown(session, row, now=now)
                await session.flush()
                return _message_from_row(row)
        except OutboxNotFoundError, StaleClaimError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def verify_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
    ) -> bool:
        """Row-lock and verify every durable condition immediately before send."""
        _require_utc(now)
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(OutboxMessageRow, claim.outbox_id)
                if seed is None:
                    raise OutboxNotFoundError("outbox_not_found")
                await _lock_account_for_intent(session, seed.intent_id)
                row = await session.get(
                    OutboxMessageRow,
                    claim.outbox_id,
                    with_for_update=True,
                )
                if row is None:
                    raise OutboxNotFoundError("outbox_not_found")
                if (
                    row.state != OutboxState.UNKNOWN_IN_FLIGHT.value
                    or row.claim_owner != claim.claim_owner
                    or row.fencing_token != claim.fencing_token
                    or row.claim_until is None
                    or row.claim_until <= now
                    or row.fixed_request_expiry is None
                    or row.fixed_request_expiry <= now
                ):
                    return False
                if (
                    row.exposure_increasing
                    and _row_authority(row) != expected_authority
                ):
                    await _poison_exposure_attempt(
                        session,
                        row,
                        reason="authority_epoch_mismatch",
                        now=now,
                    )
                    await session.flush()
                    return False
                return True
        except OutboxNotFoundError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    @asynccontextmanager
    async def hold_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
        capability: OrderAuthorityCapability,
    ) -> AsyncIterator[LockedSendFence | None]:
        """Hold account, control, intent, reservation, and outbox locks through POST."""
        require_order_authority(capability)
        _require_utc(now)
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(OutboxMessageRow, claim.outbox_id)
                if seed is None:
                    raise OutboxNotFoundError("outbox_not_found")
                await _lock_account_for_intent(session, seed.intent_id)
                intent = await session.get(
                    OrderIntentRow,
                    seed.intent_id,
                    with_for_update=True,
                )
                if intent is None:
                    raise PersistenceContractError("intent_not_found")
                control = await session.scalar(
                    select(ExecutionControlRow)
                    .where(
                        ExecutionControlRow.environment == intent.environment,
                        ExecutionControlRow.hashed_account == intent.hashed_account,
                    )
                    .with_for_update()
                )
                if control is None:
                    yield None
                    return
                if seed.exposure_increasing:
                    reservation = await session.scalar(
                        select(RiskReservationRow)
                        .where(RiskReservationRow.intent_id == seed.intent_id)
                        .with_for_update()
                    )
                    if reservation is None or reservation.state not in {
                        "ACTIVE",
                        "SUBMITTED",
                    }:
                        yield None
                        return
                row = await session.get(
                    OutboxMessageRow,
                    claim.outbox_id,
                    with_for_update=True,
                )
                if row is None:
                    raise OutboxNotFoundError("outbox_not_found")
                if not _sql_send_fence_is_live(row, claim, now):
                    yield None
                    return
                if _row_authority(row) != expected_authority:
                    if row.exposure_increasing:
                        await _poison_exposure_attempt(
                            session,
                            row,
                            reason="authority_epoch_mismatch",
                            now=now,
                        )
                        await session.flush()
                    yield None
                    return
                if (
                    not row.exposure_increasing
                    and not await _target_send_fence_allows(session, row)
                ):
                    row.state = OutboxState.POISON.value
                    row.poison_reason = "stale_target_revision"
                    row.claim_owner = None
                    row.claim_until = None
                    if row.exchange_order_id is not None:
                        order = await session.get(
                            ExchangeOrderRow,
                            row.exchange_order_id,
                            with_for_update=True,
                        )
                        if (
                            order is not None
                            and order.gate_order_id is None
                            and order.leg_id is not None
                        ):
                            order.state = VenueOrderState.CANCELLED.value
                            order.finish_as = "superseded_before_send"
                            order.terminal_at = now
                            leg = await session.get(
                                OrderLegRow,
                                order.leg_id,
                                with_for_update=True,
                            )
                            if leg is not None:
                                leg.state = "CANCELLED"
                    await session.flush()
                    yield None
                    return
                if not await _protection_send_fence_allows(session, row):
                    row.state = OutboxState.POISON.value
                    row.poison_reason = "unsafe_protection_order"
                    row.claim_owner = None
                    row.claim_until = None
                    await _latch_intent_critical(
                        session,
                        intent=intent,
                        correlation_material=f"outbox:{row.outbox_id}",
                        reason="unsafe_protection_order",
                        now=now,
                    )
                    await _poison_pending_account_exposure(
                        session,
                        intent=intent,
                        reason="critical_execution_latch",
                        now=now,
                    )
                    await session.flush()
                    yield None
                    return
                if row.exposure_increasing and (
                    _control_authority(control) != expected_authority
                    or control.state != ExecutionControlState.RUNNING.value
                    or (
                        intent.environment == "LIVE"
                        and control.live_state != "UNLOCKED"
                    )
                ):
                    yield None
                    return
                yield _SqlAlchemyLockedSendFence(
                    session,
                    message_row=row,
                    control_row=control,
                )
        except OutboxNotFoundError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def record_submission_unknown(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        occurred_at: datetime,
        capability: OrderAuthorityCapability,
    ) -> None:
        """Idempotently pause the account after an uncertain external POST."""
        require_order_authority(capability)
        _require_utc(occurred_at)
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(OutboxMessageRow, claim.outbox_id)
                if seed is None:
                    raise OutboxNotFoundError("outbox_not_found")
                await _lock_account_for_intent(session, seed.intent_id)
                intent = await session.get(
                    OrderIntentRow,
                    seed.intent_id,
                    with_for_update=True,
                )
                if intent is None:
                    raise PersistenceContractError("intent_not_found")
                control = await session.scalar(
                    select(ExecutionControlRow)
                    .where(
                        ExecutionControlRow.environment == intent.environment,
                        ExecutionControlRow.hashed_account == intent.hashed_account,
                    )
                    .with_for_update()
                )
                row = await session.get(
                    OutboxMessageRow,
                    claim.outbox_id,
                    with_for_update=True,
                )
                if control is None or row is None:
                    raise PersistenceContractError("execution_control_not_found")
                await _record_submission_unknown_in_session(
                    session,
                    outbox=row,
                    control=control,
                    reason=reason,
                    occurred_at=occurred_at,
                )
                await session.flush()
        except OutboxNotFoundError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def acknowledge(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None:
        _require_utc(now)
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(OutboxMessageRow, claim.outbox_id)
                if seed is None:
                    raise OutboxNotFoundError("outbox_not_found")
                await _lock_account_for_intent(session, seed.intent_id)
                row = await session.get(
                    OutboxMessageRow,
                    claim.outbox_id,
                    with_for_update=True,
                )
                if row is None:
                    raise OutboxNotFoundError("outbox_not_found")
                if (
                    row.state != OutboxState.UNKNOWN_IN_FLIGHT.value
                    or row.claim_owner != claim.claim_owner
                    or row.fencing_token != claim.fencing_token
                ):
                    raise StaleClaimError("stale_claim")
                if _is_linked_gate_order(row):
                    gate_result = _require_bound_gate_result(
                        row,
                        result,
                        disposition=GateOrderDisposition.ACCEPTED,
                    )
                    await _lock_account_for_intent(session, row.intent_id)
                    intent, reservation, order, leg, siblings = await _lock_gate_context(
                        session,
                        row,
                    )
                    await _persist_gate_result(
                        session,
                        intent=intent,
                        order=order,
                        leg=leg,
                        result=gate_result,
                        now=now,
                    )
                    if (
                        _gate_result_requires_reconciliation(gate_result)
                        or (
                            leg.leg_type == OrderLegType.TARGET.value
                            and order.state in _TARGET_TERMINAL_STATES
                        )
                    ):
                        await _schedule_order_reconciliation(
                            session,
                            gate_result.exchange_order_id,
                            next_poll_at=now,
                        )
                    _mark_outbox_acked(row, result.external_reference, now=now)
                    if leg.leg_type == OrderLegType.TARGET.value:
                        protection = await session.scalar(
                            select(ProtectionGenerationRow)
                            .where(
                                ProtectionGenerationRow.intent_id
                                == intent.intent_id,
                                ProtectionGenerationRow.state.notin_(
                                    ("CLOSED", "SUPERSEDED")
                                ),
                            )
                            .with_for_update()
                        )
                        if protection is not None:
                            await _mark_target_revision_active_if_ready(
                                session,
                                intent=intent,
                                protection=protection,
                                now=now,
                            )
                            if protection.target_state == "DRAINING":
                                await _resume_target_replacement(
                                    session,
                                    intent=intent,
                                    now=now,
                                )
                    if gate_result.venue_state is GateVenueState.FAILED:
                        await _terminate_later_gate_siblings(
                            session,
                            row,
                            siblings,
                            now=now,
                        )
                        if intent.state != "LATCHED_CRITICAL":
                            _set_intent_state(intent, "PAUSED", now=now)
                    elif row.exposure_increasing:
                        await _advance_intent_after_gate_accept(
                            session,
                            intent,
                            row,
                            siblings,
                            result=gate_result,
                            now=now,
                        )
                    _preserve_submitted_reservation(reservation)
                else:
                    protection_cancel_handled = False
                    if (
                        row.kind == OutboxKind.GATE_CANCEL.value
                        and row.exchange_order_id is not None
                    ):
                        await _lock_account_for_intent(session, row.intent_id)
                        intent = await session.get(
                            OrderIntentRow,
                            row.intent_id,
                            with_for_update=True,
                        )
                        order = await session.get(
                            ExchangeOrderRow,
                            row.exchange_order_id,
                            with_for_update=True,
                        )
                        leg = (
                            None
                            if order is None or order.leg_id is None
                            else await session.get(
                                OrderLegRow,
                                order.leg_id,
                                with_for_update=True,
                            )
                        )
                        if (
                            intent is not None
                            and order is not None
                            and leg is not None
                            and leg.leg_type
                            in {
                                OrderLegType.STOP.value,
                                OrderLegType.TARGET.value,
                            }
                        ):
                            gate_result = _require_bound_gate_result(
                                row,
                                result,
                                disposition=None,
                            )
                            await _persist_gate_result(
                                session,
                                intent=intent,
                                order=order,
                                leg=leg,
                                result=gate_result,
                                now=now,
                            )
                            _mark_outbox_acked(
                                row,
                                result.external_reference,
                                now=now,
                            )
                            await _schedule_order_reconciliation(
                                session,
                                order.exchange_order_id,
                                next_poll_at=now,
                            )
                            if leg.leg_type == OrderLegType.TARGET.value:
                                await _resume_target_replacement(
                                    session,
                                    intent=intent,
                                    now=now,
                                )
                            protection_cancel_handled = True
                    if not protection_cancel_handled:
                        _mark_outbox_acked(row, result.external_reference, now=now)
                        await _lock_account_for_intent(session, row.intent_id)
                        generic_reservation = await session.scalar(
                            select(RiskReservationRow)
                            .where(RiskReservationRow.intent_id == row.intent_id)
                            .with_for_update()
                        )
                        if (
                            generic_reservation is not None
                            and generic_reservation.state == "ACTIVE"
                        ):
                            generic_reservation.state = "SUBMITTED"
                await session.flush()
        except OutboxNotFoundError, StaleClaimError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def reject_definitively(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None:
        """Persist one proven Gate rejection and terminate every unsubmitted sibling."""
        _require_utc(now)
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(OutboxMessageRow, claim.outbox_id)
                if seed is None:
                    raise OutboxNotFoundError("outbox_not_found")
                await _lock_account_for_intent(session, seed.intent_id)
                row = await session.get(
                    OutboxMessageRow,
                    claim.outbox_id,
                    with_for_update=True,
                )
                if row is None:
                    raise OutboxNotFoundError("outbox_not_found")
                if (
                    row.state != OutboxState.UNKNOWN_IN_FLIGHT.value
                    or row.claim_owner != claim.claim_owner
                    or row.fencing_token != claim.fencing_token
                ):
                    raise StaleClaimError("stale_claim")
                if not _is_linked_gate_order(row):
                    raise PersistenceContractError("linked_gate_order_required")
                gate_result = _require_bound_gate_result(
                    row,
                    result,
                    disposition=GateOrderDisposition.REJECTED,
                )
                await _lock_account_for_intent(session, row.intent_id)
                intent, reservation, order, leg, siblings = await _lock_gate_context(
                    session,
                    row,
                )
                target_rejection = leg.leg_type == OrderLegType.TARGET.value
                stop_rejection = leg.leg_type == OrderLegType.STOP.value
                if target_rejection:
                    _set_intent_state(intent, "PAUSED", now=now)
                prior_exposure = await _has_prior_accepted_exposure(
                    session,
                    row,
                    siblings,
                )
                if reservation is not None and reservation.state == "SUBMITTED":
                    prior_exposure = True
                await _persist_gate_result(
                    session,
                    intent=intent,
                    order=order,
                    leg=leg,
                    result=gate_result,
                    now=now,
                    defer_stop_residual_latch=stop_rejection,
                )
                _mark_outbox_acked(row, result.external_reference, now=now)
                await _terminate_later_gate_siblings(
                    session,
                    row,
                    siblings,
                    now=now,
                )
                if target_rejection:
                    if order.gate_order_id is not None:
                        await _schedule_order_reconciliation(
                            session,
                            order.exchange_order_id,
                            next_poll_at=now,
                        )
                    protection = await session.scalar(
                        select(ProtectionGenerationRow)
                        .where(
                            ProtectionGenerationRow.intent_id == intent.intent_id,
                            ProtectionGenerationRow.state.notin_(
                                ("CLOSED", "SUPERSEDED")
                            ),
                        )
                        .with_for_update()
                    )
                    if protection is not None:
                        await _begin_target_drain(
                            session,
                            intent=intent,
                            protection=protection,
                            now=now,
                        )
                    _preserve_submitted_reservation(reservation)
                elif stop_rejection:
                    await _latch_intent_critical(
                        session,
                        intent=intent,
                        correlation_material=f"outbox:{row.outbox_id}",
                        reason="stop_order_rejected",
                        now=now,
                    )
                    await _poison_pending_account_exposure(
                        session,
                        intent=intent,
                        reason="critical_execution_latch",
                        now=now,
                    )
                    _preserve_submitted_reservation(reservation)
                elif prior_exposure:
                    _set_intent_state(intent, "PAUSED", now=now)
                    _preserve_submitted_reservation(reservation)
                else:
                    _set_intent_state(intent, "FAILED", now=now)
                    _release_reservation(reservation, now=now)
                await session.flush()
        except OutboxNotFoundError, StaleClaimError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def poison_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        _require_utc(now)
        if not isinstance(reason, str) or _SAFE_REASON.fullmatch(reason) is None:
            raise PersistenceContractError("safe_poison_reason_required")
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(OutboxMessageRow, claim.outbox_id)
                if seed is None:
                    raise OutboxNotFoundError("outbox_not_found")
                await _lock_account_for_intent(session, seed.intent_id)
                row = await session.get(
                    OutboxMessageRow,
                    claim.outbox_id,
                    with_for_update=True,
                )
                if row is None:
                    raise OutboxNotFoundError("outbox_not_found")
                if (
                    row.state != OutboxState.UNKNOWN_IN_FLIGHT.value
                    or row.claim_owner != claim.claim_owner
                    or row.fencing_token != claim.fencing_token
                ):
                    raise StaleClaimError("stale_claim")
                await _poison_exposure_attempt(
                    session,
                    row,
                    reason=reason,
                    now=now,
                )
                await session.flush()
        except OutboxNotFoundError, StaleClaimError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def merge_authoritative_position_receipt(
        self,
        *,
        intent_id: str,
        receipt: GatePositionReceipt,
        verifier: GatePositionReceiptVerifier,
        now: datetime,
    ) -> TargetPositionReceiptMergeResult:
        """Apply one trusted Gate position read to a fenced TARGET drain."""
        _require_utc(now)
        if (
            not isinstance(intent_id, str)
            or not intent_id
            or intent_id != intent_id.strip()
        ):
            raise PersistenceContractError("intent_id_required")
        if type(verifier) is not GatePositionReceiptVerifier:
            raise GatePositionReceiptAuthorityError(
                "gate_position_receipt_verifier_required"
            )
        receipt = verifier.verify(receipt)
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(OrderIntentRow, intent_id)
                if seed is None:
                    raise PersistenceContractError("intent_not_found")
                await _lock_account_for_intent(session, intent_id)
                intent = await session.get(
                    OrderIntentRow,
                    intent_id,
                    with_for_update=True,
                )
                if intent is None:
                    raise PersistenceContractError("intent_not_found")
                control = await session.scalar(
                    select(ExecutionControlRow)
                    .where(
                        ExecutionControlRow.environment == intent.environment,
                        ExecutionControlRow.hashed_account == intent.hashed_account,
                    )
                    .with_for_update()
                )
                if (
                    control is None
                    or control.environment != intent.environment
                    or control.hashed_account != intent.hashed_account
                ):
                    raise PersistenceContractError(
                        "position_receipt_account_lock_required"
                    )
                prior = await session.get(
                    GatePositionReceiptApplicationRow,
                    intent_id,
                    with_for_update=True,
                )
                result = await _merge_authoritative_position_receipt(
                    session,
                    intent=intent,
                    prior=prior,
                    receipt=receipt,
                    now=now,
                )
                await session.flush()
                return result
        except PersistenceContractError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def get(self, outbox_id: str) -> OutboxMessage:
        try:
            async with self._sessions() as session:
                row = await session.get(OutboxMessageRow, outbox_id)
                if row is None:
                    raise OutboxNotFoundError("outbox_not_found")
                return _message_from_row(row)
        except OutboxNotFoundError:
            raise
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None


class SqlAlchemyOrderReconciliationRepository:
    """PostgreSQL lease and authoritative snapshot merge adapter."""

    __slots__ = ("_sessions",)

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def schedule(
        self,
        exchange_order_id: str,
        *,
        next_poll_at: datetime,
    ) -> None:
        _require_utc(next_poll_at)
        try:
            async with self._sessions() as session, session.begin():
                await _schedule_order_reconciliation(
                    session,
                    exchange_order_id,
                    next_poll_at=next_poll_at,
                )
                await session.flush()
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> ReconciliationClaim | None:
        _require_utc(now)
        if lease <= timedelta(0):
            raise PersistenceContractError("positive_reconciliation_lease_required")
        try:
            async with self._sessions() as session, session.begin():
                row = await session.scalar(
                    select(OrderReconciliationRow)
                    .where(
                        OrderReconciliationRow.completed_at.is_(None),
                        OrderReconciliationRow.next_poll_at.is_not(None),
                        OrderReconciliationRow.next_poll_at <= now,
                        or_(
                            OrderReconciliationRow.lease_until.is_(None),
                            OrderReconciliationRow.lease_until <= now,
                        ),
                    )
                    .order_by(
                        OrderReconciliationRow.next_poll_at,
                        OrderReconciliationRow.exchange_order_id,
                    )
                    .with_for_update(skip_locked=True)
                    .limit(1)
                )
                if row is None:
                    return None
                row.lease_owner = owner
                row.lease_until = now + lease
                row.fencing_token += 1
                row.updated_at = now
                await session.flush()
                return ReconciliationClaim(
                    exchange_order_id=row.exchange_order_id,
                    lease_owner=owner,
                    lease_until=row.lease_until,
                    fencing_token=row.fencing_token,
                )
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def load_context(
        self,
        claim: ReconciliationClaim,
    ) -> ReconciliationContext:
        try:
            async with self._sessions() as session:
                reconciliation = await session.get(
                    OrderReconciliationRow,
                    claim.exchange_order_id,
                )
                _require_reconciliation_claim(reconciliation, claim)
                order = await session.get(
                    ExchangeOrderRow,
                    claim.exchange_order_id,
                )
                if order is None:
                    raise PersistenceContractError("exchange_order_not_found")
                outbox = await session.scalar(
                    select(OutboxMessageRow)
                    .where(
                        OutboxMessageRow.exchange_order_id
                        == claim.exchange_order_id
                    )
                    .order_by(OutboxMessageRow.created_at)
                    .limit(1)
                )
                return ReconciliationContext(
                    exchange_order_id=order.exchange_order_id,
                    gate_order_id=order.gate_order_id,
                    client_text=order.client_text,
                    prior_submission_outcome=_prior_submission_outcome(order),
                    requested_venue_quantity=_db_decimal(
                        order.requested_venue_quantity
                    ),
                    venue_quantity_unit=VenueQuantityUnit(
                        order.venue_quantity_unit
                    ),
                    quanto_multiplier=(
                        None
                        if order.quanto_multiplier is None
                        else _db_decimal(order.quanto_multiplier)
                    ),
                    payload_ref=None if outbox is None else outbox.payload_ref,
                    submission_sequence=(
                        None if outbox is None else outbox.submission_sequence
                    ),
                    request_started_at=(
                        None if outbox is None else outbox.request_started_at
                    ),
                    fixed_request_expiry=(
                        None if outbox is None else outbox.fixed_request_expiry
                    ),
                )
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def merge_snapshot(
        self,
        claim: ReconciliationClaim,
        snapshot: GateAuthoritativeOrderSnapshot,
        *,
        now: datetime,
        poll_after: timedelta,
        fill_stability_window: timedelta,
    ) -> ReconciliationMergeResult:
        _require_utc(now)
        if poll_after <= timedelta(0) or fill_stability_window < timedelta(0):
            raise PersistenceContractError("valid_reconciliation_intervals_required")
        try:
            async with self._sessions() as session, session.begin():
                seed = await session.get(
                    ExchangeOrderRow,
                    claim.exchange_order_id,
                )
                if seed is None:
                    raise PersistenceContractError("exchange_order_not_found")
                await _lock_account_for_intent(session, seed.intent_id)
                reconciliation = await session.get(
                    OrderReconciliationRow,
                    claim.exchange_order_id,
                    with_for_update=True,
                )
                _require_reconciliation_claim(reconciliation, claim, now=now)
                order = await session.get(
                    ExchangeOrderRow,
                    claim.exchange_order_id,
                    with_for_update=True,
                )
                if order is None or order.leg_id is None:
                    raise PersistenceContractError("linked_exchange_order_required")
                intent = await session.get(
                    OrderIntentRow,
                    order.intent_id,
                    with_for_update=True,
                )
                leg = await session.get(
                    OrderLegRow,
                    order.leg_id,
                    with_for_update=True,
                )
                if intent is None or leg is None:
                    raise PersistenceContractError("linked_order_leg_required")
                if (
                    snapshot.client_text != order.client_text
                    or snapshot.gate_order_id
                    != (order.gate_order_id or snapshot.gate_order_id)
                    or snapshot.requested_venue_quantity
                    != _db_decimal(order.requested_venue_quantity)
                ):
                    raise PersistenceContractError(
                        "reconciliation_snapshot_binding_mismatch"
                    )
                merged = await _merge_order_snapshot(
                    session,
                    intent=intent,
                    order=order,
                    leg=leg,
                    snapshot=snapshot,
                    now=now,
                    evidence_source=OrderEvidenceSource.AUTHORITATIVE_READ,
                    audit_writer=_AUDIT_WRITER,
                )
                await _activate_pending_stop_if_working(
                    session,
                    order=order,
                    venue_state=snapshot.venue_state,
                    now=now,
                )
                terminal = snapshot.venue_state in {
                    VenueOrderState.FILLED,
                    VenueOrderState.CANCELLED,
                    VenueOrderState.FAILED,
                    VenueOrderState.LIQUIDATED,
                    VenueOrderState.AUTO_DELEVERAGED,
                }
                if reconciliation.last_snapshot_hash != snapshot.snapshot_hash:
                    reconciliation.last_snapshot_hash = snapshot.snapshot_hash
                    reconciliation.same_snapshot_count = 1
                    reconciliation.fill_stable_after = (
                        now + fill_stability_window if terminal else None
                    )
                else:
                    reconciliation.same_snapshot_count += 1
                    if terminal and reconciliation.fill_stable_after is None:
                        reconciliation.fill_stable_after = (
                            now + fill_stability_window
                        )
                completed = (
                    terminal
                    and reconciliation.fill_stable_after is not None
                    and now >= reconciliation.fill_stable_after
                    and reconciliation.same_snapshot_count >= 2
                )
                reconciliation.lease_owner = None
                reconciliation.lease_until = None
                reconciliation.last_error_label = None
                reconciliation.last_polled_at = now
                reconciliation.completed_at = now if completed else None
                reconciliation.next_poll_at = (
                    None if completed else now + poll_after
                )
                reconciliation.updated_at = now
                if leg.leg_type == OrderLegType.TARGET.value:
                    protection = await session.scalar(
                        select(ProtectionGenerationRow)
                        .where(
                            ProtectionGenerationRow.intent_id
                            == intent.intent_id,
                            ProtectionGenerationRow.state.notin_(
                                ("CLOSED", "SUPERSEDED")
                            ),
                        )
                        .with_for_update()
                    )
                    if protection is not None:
                        if protection.target_state in {"CREATING", "ACTIVE"}:
                            await _mark_target_revision_active_if_ready(
                                session,
                                intent=intent,
                                protection=protection,
                                now=now,
                            )
                        if protection.target_state == "DRAINING":
                            await _resume_target_replacement(
                                session,
                                intent=intent,
                                now=now,
                            )
                await session.flush()
                return ReconciliationMergeResult(
                    exchange_order_id=order.exchange_order_id,
                    venue_state=snapshot.venue_state,
                    new_fill_ids=merged.new_fill_ids,
                    authoritative_owned_quantity=merged.authoritative_owned_quantity,
                    protection_generation=merged.protection_generation,
                    completed=completed,
                    next_poll_at=reconciliation.next_poll_at,
                )
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None

    async def defer(
        self,
        claim: ReconciliationClaim,
        *,
        now: datetime,
        next_poll_at: datetime,
        error_label: str,
    ) -> None:
        _require_utc(now)
        _require_utc(next_poll_at)
        if next_poll_at <= now or not isinstance(error_label, str):
            raise PersistenceContractError("valid_reconciliation_defer_required")
        try:
            async with self._sessions() as session, session.begin():
                row = await session.get(
                    OrderReconciliationRow,
                    claim.exchange_order_id,
                    with_for_update=True,
                )
                _require_reconciliation_claim(row, claim, now=now)
                row.lease_owner = None
                row.lease_until = None
                row.next_poll_at = next_poll_at
                row.last_error_label = error_label
                row.last_polled_at = now
                row.updated_at = now
                await session.flush()
        except SQLAlchemyError:
            raise RepositoryUnavailableError("repository_unavailable") from None


def validate_intent_outbox_pair(intent: OrderIntentRecord, message: OutboxMessage) -> None:
    if not isinstance(intent, OrderIntentRecord) or not isinstance(message, OutboxMessage):
        raise PersistenceContractError("intent_outbox_pair_required")
    _require_utc(intent.created_at)
    if message.state is not OutboxState.PENDING:
        raise PersistenceContractError("pending_outbox_required")
    if message.intent_id != intent.intent_id or message.authority != intent.authority:
        raise PersistenceContractError("intent_outbox_authority_mismatch")
    if intent.source_type == "AUTOMATED" and (
        intent.strategy_version_id is None or intent.dataset_snapshot_id is None
    ):
        raise PersistenceContractError("automated_provenance_required")


def validate_intent_outbox_envelope(
    intent: OrderIntentRecord,
    message: OutboxMessage | tuple[OutboxMessage, ...],
    envelope: ManualPreSendEnvelope,
) -> None:
    """Reject every incomplete or cross-bound manual persistence tuple."""
    _validated_manual_gate_plan(intent, message, envelope)


def _validated_manual_gate_plan(
    intent: OrderIntentRecord,
    message: OutboxMessage | tuple[OutboxMessage, ...],
    envelope: ManualPreSendEnvelope,
) -> tuple[tuple[OutboxMessage, ...], VerifiedManualGatePlan]:
    messages = _normalize_outbox_messages(message)
    for outbox in messages:
        validate_intent_outbox_pair(intent, outbox)
    if not isinstance(envelope, ManualPreSendEnvelope):
        raise PersistenceContractError("manual_pre_send_envelope_required")
    try:
        envelope.verify()
        plan = build_manual_gate_plan(envelope)
        common_bindings = (
            intent.source_type == "MANUAL",
            envelope.intent_id == intent.intent_id,
            envelope.authority == intent.authority,
            envelope.environment.value == intent.environment,
            envelope.hashed_account == intent.hashed_account,
            envelope.market.value == intent.market_type,
            envelope.symbol == intent.symbol,
            envelope.base_asset == intent.base_asset,
            envelope.direction.value == intent.direction,
            envelope.risk_request.symbol == intent.symbol,
            envelope.risk_request.base_asset == intent.base_asset,
            decimal_from(intent.budget_usdt) == envelope.preview.budget,
            decimal_from(intent.planned_loss)
            == max(
                envelope.risk_request.planned_loss,
                envelope.risk_request.gap_stressed_loss,
            ),
        )
    except Exception:
        raise PersistenceContractError("intent_outbox_envelope_mismatch") from None
    if not all(common_bindings):
        raise PersistenceContractError("intent_outbox_envelope_mismatch")
    if len(messages) != len(plan.legs) or not messages:
        raise PersistenceContractError("complete_ordered_gate_plan_required")
    for index, (outbox, gate_leg) in enumerate(zip(messages, plan.legs, strict=True)):
        exact_binding = (
            outbox.kind is OutboxKind.GATE_ORDER,
            outbox.exposure_increasing is True,
            outbox.intent_id == intent.intent_id,
            outbox.payload_ref == envelope.payload_ref,
            outbox.authority == intent.authority,
        )
        if not all(exact_binding):
            raise PersistenceContractError("intent_outbox_envelope_mismatch")
        exact_order = (
            outbox.submission_sequence == index == gate_leg.index,
            outbox.exchange_order_id == _manual_exchange_order_id(gate_leg),
        )
        if not all(exact_order):
            raise PersistenceContractError("complete_ordered_gate_plan_required")
    if len({outbox.outbox_id for outbox in messages}) != len(messages) or len(
        {outbox.idempotency_key for outbox in messages}
    ) != len(messages):
        raise PersistenceContractError("complete_ordered_gate_plan_required")
    return messages, plan


def _normalize_outbox_messages(
    value: OutboxMessage | tuple[OutboxMessage, ...],
) -> tuple[OutboxMessage, ...]:
    if isinstance(value, OutboxMessage):
        return (value,)
    if not isinstance(value, tuple) or not value or any(
        not isinstance(message, OutboxMessage) for message in value
    ):
        raise PersistenceContractError("intent_outbox_pair_required")
    return value


def _account_lock_key(environment: str, hashed_account: str) -> int:
    material = f"{environment}\0{hashed_account}".encode()
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "big", signed=True)


def _sql_send_fence_is_live(
    row: OutboxMessageRow,
    claim: OutboxClaim,
    now: datetime,
) -> bool:
    return (
        row.state == OutboxState.UNKNOWN_IN_FLIGHT.value
        and row.claim_owner == claim.claim_owner
        and row.fencing_token == claim.fencing_token
        and row.claim_until is not None
        and row.claim_until > now
        and row.fixed_request_expiry is not None
        and row.fixed_request_expiry > now
    )


async def _target_send_fence_allows(
    session: AsyncSession,
    row: OutboxMessageRow,
) -> bool:
    if (
        row.kind != OutboxKind.GATE_ORDER.value
        or row.exchange_order_id is None
    ):
        return True
    order = await session.get(
        ExchangeOrderRow,
        row.exchange_order_id,
        with_for_update=True,
    )
    if order is None or order.leg_id is None:
        return True
    leg = await session.get(OrderLegRow, order.leg_id, with_for_update=True)
    if leg is None or leg.leg_type != OrderLegType.TARGET.value:
        return True
    intent = await session.get(OrderIntentRow, row.intent_id, with_for_update=True)
    if intent is None or intent.market_type != MarketType.PERPETUAL.value:
        return False
    protection = await session.scalar(
        select(ProtectionGenerationRow)
        .where(
            ProtectionGenerationRow.intent_id == row.intent_id,
            ProtectionGenerationRow.state.notin_(("CLOSED", "SUPERSEDED")),
        )
        .with_for_update()
    )
    if (
        protection is None
        or leg.target_revision != protection.target_revision
        or protection.target_state not in {"CREATING", "ACTIVE"}
        or protection.active_stop_exchange_order_id is None
    ):
        return False
    active_stop = await session.get(
        ExchangeOrderRow,
        protection.active_stop_exchange_order_id,
        with_for_update=True,
    )
    if (
        active_stop is None
        or active_stop.intent_id != row.intent_id
        or active_stop.leg_id is None
        or active_stop.gate_order_id is None
        or active_stop.state
        not in {
            VenueOrderState.WORKING.value,
            VenueOrderState.PARTIALLY_FILLED.value,
        }
    ):
        return False
    active_stop_leg = await session.get(
        OrderLegRow,
        active_stop.leg_id,
        with_for_update=True,
    )
    return (
        active_stop_leg is not None
        and active_stop_leg.intent_id == row.intent_id
        and active_stop_leg.leg_type == OrderLegType.STOP.value
    )


async def _protection_send_fence_allows(
    session: AsyncSession,
    row: OutboxMessageRow,
) -> bool:
    if (
        row.kind != OutboxKind.GATE_ORDER.value
        or row.exposure_increasing
    ):
        return True
    if row.exchange_order_id is None:
        return False
    order = await session.get(
        ExchangeOrderRow,
        row.exchange_order_id,
        with_for_update=True,
    )
    if order is None or order.leg_id is None or order.intent_id != row.intent_id:
        return False
    leg = await session.get(OrderLegRow, order.leg_id, with_for_update=True)
    intent = await session.get(
        OrderIntentRow,
        row.intent_id,
        with_for_update=True,
    )
    if (
        leg is None
        or intent is None
        or leg.intent_id != row.intent_id
        or leg.leg_type
        not in {OrderLegType.STOP.value, OrderLegType.TARGET.value}
        or order.action != SubmissionAction.CLOSE.value
        or order.side
        != (
            OrderSide.SELL.value
            if intent.direction == PositionDirection.LONG.value
            else OrderSide.BUY.value
        )
        or _db_decimal(order.requested_venue_quantity)
        != _db_decimal(leg.requested_quantity)
    ):
        return False
    owned = await _authoritative_owned_quantity(
        session,
        intent_id=row.intent_id,
    )
    requested = _db_decimal(order.requested_venue_quantity)
    # Each perpetual CLOSE is serialized by the sender as reduce-only. STOP and
    # TARGET orders may therefore each cover the owned quantity concurrently
    # without either order being able to create reverse exposure.
    return owned >= requested > 0


def _control_authority(row: ExecutionControlRow) -> AuthorityEpochs:
    return AuthorityEpochs(
        execution_attestation_id=row.execution_attestation_id,
        live_epoch=row.live_epoch,
        risk_policy_epoch=row.risk_policy_epoch,
    )


def _control_from_row(row: ExecutionControlRow) -> ExecutionControl:
    return ExecutionControl(
        account=ExecutionAccount(
            environment=row.environment,
            hashed_account=row.hashed_account,
        ),
        state=ExecutionControlState(row.state),
        live_state=row.live_state,
        authority=_control_authority(row),
        incident_epoch=row.incident_epoch,
        reason=row.reason,
        version=row.version,
        updated_at=row.updated_at,
    )


async def _record_submission_unknown_in_session(
    session: AsyncSession,
    *,
    outbox: OutboxMessageRow,
    control: ExecutionControlRow,
    reason: str,
    occurred_at: datetime,
) -> None:
    if not isinstance(reason, str) or _SAFE_REASON.fullmatch(reason) is None:
        raise PersistenceContractError("safe_incident_reason_required")
    occurred = ensure_utc(occurred_at)
    correlation_ref = "sha256:" + hashlib.sha256(
        f"outbox:{outbox.outbox_id}".encode("ascii")
    ).hexdigest()
    existing = await session.scalar(
        select(ExecutionIncidentRow)
        .where(
            ExecutionIncidentRow.execution_control_id
            == control.execution_control_id,
            ExecutionIncidentRow.correlation_ref == correlation_ref,
            ExecutionIncidentRow.reason == reason,
        )
        .with_for_update()
    )
    if existing is not None:
        return
    paused = pause_new_exposure(
        _control_from_row(control),
        reason=reason,
        occurred_at=occurred,
    )
    control.state = paused.state.value
    control.incident_epoch = paused.incident_epoch
    control.reason = paused.reason
    control.version = paused.version
    control.updated_at = paused.updated_at
    session.add(
        ExecutionIncidentRow(
            incident_id=str(
                uuid5(
                    NAMESPACE_URL,
                    "money-pipe:execution-incident:"
                    f"{control.execution_control_id}:{correlation_ref}:{reason}",
                )
            ),
            execution_control_id=control.execution_control_id,
            correlation_ref=correlation_ref,
            reason=reason,
            state="OPEN",
            opened_at=occurred,
            resolved_at=None,
        )
    )


async def _record_critical_incident_in_session(
    session: AsyncSession,
    *,
    control: ExecutionControlRow,
    correlation_ref: str,
    reason: str,
    occurred_at: datetime,
) -> None:
    if (
        not isinstance(reason, str)
        or _SAFE_REASON.fullmatch(reason) is None
        or not isinstance(correlation_ref, str)
        or not correlation_ref.startswith("sha256:")
    ):
        raise PersistenceContractError("safe_incident_reason_required")
    occurred = ensure_utc(occurred_at)
    existing = await session.scalar(
        select(ExecutionIncidentRow)
        .where(
            ExecutionIncidentRow.execution_control_id
            == control.execution_control_id,
            ExecutionIncidentRow.correlation_ref == correlation_ref,
            ExecutionIncidentRow.reason == reason,
        )
        .with_for_update()
    )
    latched = latch_critical(
        _control_from_row(control),
        reason=reason,
        occurred_at=occurred,
    )
    control.state = latched.state.value
    control.incident_epoch = latched.incident_epoch
    control.reason = latched.reason
    control.version = latched.version
    control.updated_at = latched.updated_at
    if existing is not None:
        return
    session.add(
        ExecutionIncidentRow(
            incident_id=str(
                uuid5(
                    NAMESPACE_URL,
                    "money-pipe:execution-incident:"
                    f"{control.execution_control_id}:{correlation_ref}:{reason}",
                )
            ),
            execution_control_id=control.execution_control_id,
            correlation_ref=correlation_ref,
            reason=reason,
            state="OPEN",
            opened_at=occurred,
            resolved_at=None,
        )
    )


async def _latch_intent_critical(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    correlation_material: str,
    reason: str,
    now: datetime,
) -> None:
    control = await session.scalar(
        select(ExecutionControlRow)
        .where(
            ExecutionControlRow.environment == intent.environment,
            ExecutionControlRow.hashed_account == intent.hashed_account,
        )
        .with_for_update()
    )
    if control is None:
        raise PersistenceContractError("execution_control_not_found")
    correlation_ref = "sha256:" + hashlib.sha256(
        correlation_material.encode("ascii")
    ).hexdigest()
    await _record_critical_incident_in_session(
        session,
        control=control,
        correlation_ref=correlation_ref,
        reason=reason,
        occurred_at=now,
    )
    _set_intent_state(intent, "LATCHED_CRITICAL", now=now)


async def _poison_pending_account_exposure(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    reason: str,
    now: datetime,
) -> None:
    account_intent_ids = select(OrderIntentRow.intent_id).where(
        OrderIntentRow.environment == intent.environment,
        OrderIntentRow.hashed_account == intent.hashed_account,
    )
    rows = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(
                OutboxMessageRow.intent_id.in_(account_intent_ids),
                OutboxMessageRow.exposure_increasing.is_(True),
                OutboxMessageRow.state.in_(
                    (OutboxState.PENDING.value, OutboxState.CLAIMED.value)
                ),
            )
            .with_for_update()
        )
    )
    for row in rows:
        if (
            not row.exposure_increasing
            or row.state
            not in {OutboxState.PENDING.value, OutboxState.CLAIMED.value}
        ):
            continue
        candidate_intent = await session.get(
            OrderIntentRow,
            row.intent_id,
            with_for_update=True,
        )
        if (
            candidate_intent is None
            or candidate_intent.environment != intent.environment
            or candidate_intent.hashed_account != intent.hashed_account
        ):
            continue
        row.state = OutboxState.POISON.value
        row.poison_reason = reason
        row.claim_owner = None
        row.claim_until = None
        if candidate_intent.intent_id != intent.intent_id:
            _set_intent_state(candidate_intent, "PAUSED", now=now)


async def _lock_account_for_intent(
    session: AsyncSession,
    intent_id: str,
) -> None:
    intent = await session.get(OrderIntentRow, intent_id)
    if intent is None:
        raise PersistenceContractError("intent_not_found")
    await session.execute(
        select(
            func.pg_advisory_xact_lock(_account_lock_key(intent.environment, intent.hashed_account))
        )
    )


async def _fail_exposure_intent(
    session: AsyncSession,
    outbox: OutboxMessageRow,
    *,
    now: datetime,
) -> None:
    if not outbox.exposure_increasing:
        return
    intent = await session.scalar(
        select(OrderIntentRow).where(OrderIntentRow.intent_id == outbox.intent_id).with_for_update()
    )
    if intent is None:
        raise PersistenceContractError("intent_not_found")
    if intent.state in ACTIVE_INTENT_STATES:
        intent.state = "FAILED"
        intent.version += 1
        intent.updated_at = now


async def _mark_linked_submission_unknown(
    session: AsyncSession,
    outbox: OutboxMessageRow,
    *,
    now: datetime,
) -> None:
    if outbox.kind != OutboxKind.GATE_ORDER.value or outbox.exchange_order_id is None:
        return
    order = await session.get(
        ExchangeOrderRow,
        outbox.exchange_order_id,
        with_for_update=True,
    )
    if order is None or order.intent_id != outbox.intent_id or order.leg_id is None:
        raise PersistenceContractError("linked_exchange_order_required")
    leg = await session.get(OrderLegRow, order.leg_id, with_for_update=True)
    intent = await session.get(OrderIntentRow, outbox.intent_id, with_for_update=True)
    if leg is None or intent is None or leg.intent_id != outbox.intent_id:
        raise PersistenceContractError("linked_order_leg_required")
    if order.state not in ("CREATED", "SUBMITTING") or leg.state not in (
        "PLANNED",
        "SUBMITTING",
    ):
        raise PersistenceContractError("linked_submission_state_mismatch")
    if intent.state == "PERSISTED":
        intent.state = "SUBMITTING"
        intent.version += 1
        intent.updated_at = now
    elif intent.state not in ("SUBMITTING", "WORKING", "PARTIALLY_FILLED"):
        raise PersistenceContractError("linked_intent_state_mismatch")
    leg.state = "SUBMITTING"
    order.state = "UNKNOWN_IN_FLIGHT"


def _is_linked_gate_order(row: OutboxMessageRow) -> bool:
    return row.kind == OutboxKind.GATE_ORDER.value and row.exchange_order_id is not None


def _gate_result_requires_reconciliation(result: GateOrderResult) -> bool:
    return result.venue_state in {
        GateVenueState.SUBMITTED,
        GateVenueState.ORDER_OPEN,
        VenueOrderState.SUBMISSION_UNKNOWN,
        VenueOrderState.WORKING,
        VenueOrderState.PARTIALLY_FILLED,
    }


async def _schedule_order_reconciliation(
    session: AsyncSession,
    exchange_order_id: str,
    *,
    next_poll_at: datetime,
) -> None:
    row = await session.get(
        OrderReconciliationRow,
        exchange_order_id,
        with_for_update=True,
    )
    if row is None:
        session.add(
            OrderReconciliationRow(
                exchange_order_id=exchange_order_id,
                next_poll_at=next_poll_at,
                lease_owner=None,
                lease_until=None,
                fencing_token=0,
                fill_stable_after=None,
                last_snapshot_hash=None,
                same_snapshot_count=0,
                last_error_label=None,
                last_polled_at=None,
                completed_at=None,
                created_at=next_poll_at,
                updated_at=next_poll_at,
            )
        )
        return
    if row.completed_at is None and (
        row.next_poll_at is None or next_poll_at < row.next_poll_at
    ):
        row.next_poll_at = next_poll_at
        row.updated_at = next_poll_at


def _require_reconciliation_claim(
    row: OrderReconciliationRow | None,
    claim: ReconciliationClaim,
    *,
    now: datetime | None = None,
) -> None:
    if (
        row is None
        or row.lease_owner != claim.lease_owner
        or row.lease_until != claim.lease_until
        or row.fencing_token != claim.fencing_token
        or (now is not None and (row.lease_until is None or row.lease_until <= now))
    ):
        raise StaleReconciliationClaimError("stale_reconciliation_claim")


def _prior_submission_outcome(order: ExchangeOrderRow) -> GateSubmissionOutcome:
    if order.venue_state in {
        "UNKNOWN_IN_FLIGHT",
        "SUBMITTED",
        VenueOrderState.SUBMISSION_UNKNOWN.value,
    }:
        return GateSubmissionOutcome.SUBMISSION_UNKNOWN
    if order.venue_state in {
        "ORDER_OPEN",
        VenueOrderState.WORKING.value,
    }:
        return GateSubmissionOutcome.RECONCILED_OPEN
    if order.venue_state in {
        "PARTIALLY_FILLED",
        VenueOrderState.PARTIALLY_FILLED.value,
    }:
        return GateSubmissionOutcome.RECONCILED_PARTIAL
    return GateSubmissionOutcome.RECONCILED_TERMINAL


def _require_bound_gate_result(
    row: OutboxMessageRow,
    receipt: SendReceipt,
    *,
    disposition: GateOrderDisposition | None,
) -> GateOrderResult:
    result = getattr(receipt, "gate_order_result", None)
    if not isinstance(result, GateOrderResult):
        raise PersistenceContractError("gate_order_result_required")
    if disposition is not None and result.disposition is not disposition:
        code = (
            "accepted_gate_result_required"
            if disposition is GateOrderDisposition.ACCEPTED
            else "rejected_gate_result_required"
        )
        raise PersistenceContractError(code)
    if (
        not isinstance(receipt.external_reference, str)
        or receipt.external_reference != result.result_hash
    ):
        raise PersistenceContractError("gate_result_reference_mismatch")
    if result.exchange_order_id != row.exchange_order_id:
        raise PersistenceContractError("gate_result_binding_mismatch")
    return result


async def _lock_gate_context(
    session: AsyncSession,
    row: OutboxMessageRow,
) -> tuple[
    OrderIntentRow,
    RiskReservationRow,
    ExchangeOrderRow,
    OrderLegRow,
    tuple[OutboxMessageRow, ...],
]:
    intent = await session.get(OrderIntentRow, row.intent_id, with_for_update=True)
    reservation = await session.scalar(
        select(RiskReservationRow)
        .where(RiskReservationRow.intent_id == row.intent_id)
        .with_for_update()
    )
    siblings = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(
                OutboxMessageRow.intent_id == row.intent_id,
                OutboxMessageRow.kind == OutboxKind.GATE_ORDER.value,
            )
            .order_by(OutboxMessageRow.submission_sequence, OutboxMessageRow.outbox_id)
            .with_for_update()
        )
    )
    if intent is None:
        raise PersistenceContractError("intent_not_found")
    if reservation is None:
        raise PersistenceContractError("risk_reservation_not_found")
    if not any(sibling.outbox_id == row.outbox_id for sibling in siblings):
        raise PersistenceContractError("linked_gate_outbox_required")
    sequences = tuple(sibling.submission_sequence for sibling in siblings)
    if len(sequences) != len(set(sequences)):
        raise PersistenceContractError("linked_submission_sequence_corrupt")
    if row.exchange_order_id is None:
        raise PersistenceContractError("linked_exchange_order_required")
    order = await session.get(
        ExchangeOrderRow,
        row.exchange_order_id,
        with_for_update=True,
    )
    if order is None or order.intent_id != row.intent_id or order.leg_id is None:
        raise PersistenceContractError("linked_exchange_order_required")
    leg = await session.get(OrderLegRow, order.leg_id, with_for_update=True)
    if leg is None or leg.intent_id != row.intent_id:
        raise PersistenceContractError("linked_order_leg_required")
    return intent, reservation, order, leg, siblings


async def _merge_order_snapshot(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    order: ExchangeOrderRow,
    leg: OrderLegRow,
    snapshot: GateAuthoritativeOrderSnapshot,
    evidence_source: OrderEvidenceSource,
    now: datetime,
    audit_writer: SqlAlchemyAuditWriter,
) -> OrderMergeResult:
    """Merge an authoritative read through the same core used by direct POST evidence."""
    multiplier = (
        Decimal(1)
        if order.quanto_multiplier is None
        else _db_decimal(order.quanto_multiplier)
    )
    disposition = (
        GateOrderDisposition.REJECTED
        if snapshot.venue_state is VenueOrderState.FAILED
        and snapshot.cumulative_venue_fill.is_zero()
        else GateOrderDisposition.ACCEPTED
    )
    result = GateOrderResult.build(
        exchange_order_id=order.exchange_order_id,
        client_text=order.client_text,
        logical_submission_hash=order.logical_submission_hash,
        gate_order_id=snapshot.gate_order_id,
        venue_state=snapshot.venue_state,
        requested_venue_quantity=snapshot.requested_venue_quantity,
        cumulative_venue_fill=snapshot.cumulative_venue_fill,
        order_left_venue_quantity=snapshot.left_venue_quantity,
        quantity_unit=VenueQuantityUnit(order.venue_quantity_unit),
        quanto_multiplier=multiplier,
        fills=snapshot.fills,
        finish_as=snapshot.finish_as,
        disposition=disposition,
    )
    return await _persist_gate_result(
        session,
        intent=intent,
        order=order,
        leg=leg,
        result=result,
        now=now,
        evidence_source=evidence_source,
        audit_writer=audit_writer,
    )


async def _persist_gate_result(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    order: ExchangeOrderRow,
    leg: OrderLegRow,
    result: GateOrderResult,
    now: datetime,
    evidence_source: OrderEvidenceSource = OrderEvidenceSource.POST_RESPONSE,
    audit_writer: SqlAlchemyAuditWriter = _AUDIT_WRITER,
    defer_stop_residual_latch: bool = False,
) -> OrderMergeResult:
    if not isinstance(evidence_source, OrderEvidenceSource):
        raise PersistenceContractError("order_evidence_source_required")
    if (
        result.exchange_order_id != order.exchange_order_id
        or result.client_text != order.client_text
        or result.logical_submission_hash != order.logical_submission_hash
        or result.requested_quantity != order.quantity
        or leg.requested_quantity != order.quantity
    ):
        raise PersistenceContractError("gate_result_binding_mismatch")
    if order.gate_order_id is not None and order.gate_order_id != result.gate_order_id:
        raise PersistenceContractError("gate_order_identity_conflict")
    if result.cumulative_fill < leg.filled_quantity:
        raise PersistenceContractError("gate_result_fill_regression")

    existing_fills: dict[str, FillRow] = {}
    if result.fill_ids:
        existing_fills = {
            fill.gate_trade_id: fill
            for fill in await session.scalars(
                select(FillRow)
                .where(
                    FillRow.environment == intent.environment,
                    FillRow.hashed_account == intent.hashed_account,
                    FillRow.gate_trade_id.in_(result.fill_ids),
                )
                .with_for_update()
            )
        }
    for fill in result.fills:
        existing = existing_fills.get(fill.gate_trade_id)
        if existing is not None and not _fill_matches_gate_result(
            existing,
            fill,
            intent=intent,
            order=order,
        ):
            raise PersistenceContractError("fill_identity_conflict")

    existing_update = await session.scalar(
        select(ExchangeOrderUpdateRow)
        .where(
            ExchangeOrderUpdateRow.exchange_order_id == order.exchange_order_id,
            ExchangeOrderUpdateRow.result_hash == result.result_hash,
        )
        .with_for_update()
    )
    if existing_update is not None:
        if (
            existing_update.state != result.venue_state.value
            or existing_update.cumulative_fill != result.cumulative_fill
        ):
            raise PersistenceContractError("gate_update_identity_conflict")
        return await _current_order_merge_result(
            session,
            intent=intent,
            order=order,
            result=result,
        )

    next_version = order.version + 1
    session.add(
        ExchangeOrderUpdateRow(
            order_update_id=str(
                uuid5(
                    NAMESPACE_URL,
                    "money-pipe:gate-order-update:"
                    + order.exchange_order_id
                    + ":"
                    + result.result_hash,
                )
            ),
            exchange_order_id=order.exchange_order_id,
            exchange_update_id=result.result_hash,
            exchange_version=next_version,
            state=result.venue_state.value,
            cumulative_fill=result.cumulative_fill,
            evidence_source=evidence_source.value,
            result_hash=result.result_hash,
            event_at=now,
        )
    )
    new_fills = tuple(
        fill for fill in result.fills if fill.gate_trade_id not in existing_fills
    )
    for fill in new_fills:
        if fill.gate_trade_id not in existing_fills:
            session.add(
                _fill_row(
                    fill,
                    intent=intent,
                    order=order,
                    now=now,
                )
            )

    normalized_state = _normalized_order_state(result)
    order.gate_order_id = result.gate_order_id
    order.state = _exchange_order_state(result)
    order.finish_as = result.finish_as
    order.last_reconciled_at = now
    order.terminal_at = (
        now if normalized_state.value in _TARGET_TERMINAL_STATES else None
    )
    order.version = next_version
    leg.filled_quantity = result.cumulative_fill
    leg.owned_quantity = max(
        Decimal(0),
        result.cumulative_fill - leg.exited_quantity,
    )
    if normalized_state.value in _TARGET_TERMINAL_STATES:
        leg.state = normalized_state.value
    elif result.cumulative_fill == result.requested_quantity:
        leg.state = "FILLED"
    elif result.cumulative_fill > 0:
        leg.state = "PARTIALLY_FILLED"
    elif result.disposition is GateOrderDisposition.REJECTED:
        leg.state = "FAILED"
    else:
        leg.state = "WORKING"

    await _persist_owned_quantity_entries(
        session,
        intent=intent,
        order=order,
        leg=leg,
        result=result,
        new_fills=new_fills,
        now=now,
    )
    await session.flush()
    authoritative_owned = await _authoritative_owned_quantity(
        session,
        intent_id=intent.intent_id,
    )
    protection_generation = await _current_protection_generation(
        session,
        intent_id=intent.intent_id,
    )
    terminal = _normalized_order_state(result).value in _TARGET_TERMINAL_STATES
    if leg.leg_type == OrderLegType.STOP.value:
        await _activate_pending_stop_if_working(
            session,
            order=order,
            venue_state=_normalized_order_state(result),
            now=now,
        )
        protection_generation = await _current_protection_generation(
            session,
            intent_id=intent.intent_id,
        )
    if authoritative_owned < 0:
        await _latch_intent_critical(
            session,
            intent=intent,
            correlation_material=f"order:{order.exchange_order_id}",
            reason="negative_owned_quantity",
            now=now,
        )
        await _poison_pending_account_exposure(
            session,
            intent=intent,
            reason="critical_execution_latch",
            now=now,
        )
    elif new_fills and leg.leg_type == OrderLegType.ENTRY.value:
        protection_generation = await _persist_protection_plan(
            session,
            intent=intent,
            authoritative_owned=authoritative_owned,
            now=now,
        )
    elif (
        leg.leg_type in {OrderLegType.STOP.value, OrderLegType.TARGET.value}
        and (new_fills or terminal)
    ):
        if authoritative_owned == 0:
            protection_generation = await _drain_protection_after_zero(
                session,
                intent=intent,
                completed_order=order,
                now=now,
            )
        else:
            protection_generation = await _persist_protection_plan(
                session,
                intent=intent,
                authoritative_owned=authoritative_owned,
                now=now,
            )
    stop_residual_is_critical = (
        not defer_stop_residual_latch
        and leg.leg_type == OrderLegType.STOP.value
        and terminal
        and authoritative_owned > 0
        and (
            normalized_state is not VenueOrderState.CANCELLED
            or result.finish_as != "cancelled"
        )
    )
    if stop_residual_is_critical:
        await _latch_intent_critical(
            session,
            intent=intent,
            correlation_material=f"order:{order.exchange_order_id}",
            reason="stop_residual_not_closed",
            now=now,
        )
        await _poison_pending_account_exposure(
            session,
            intent=intent,
            reason="critical_execution_latch",
            now=now,
        )

    gate_event = await audit_writer.append(
        session,
        AuditEventDraft(
            event_type="gate.result.reconciled",
            entity_ref=f"intent:{intent.intent_id}",
            redacted_payload_ref=None,
            source_hash=result.result_hash,
            causal_parent_refs=(),
            evidence_refs=(result.result_hash,),
            occurred_at=now,
        ),
        recorded_at=now,
    )
    fill_event_hashes: list[str] = []
    for fill in new_fills:
        fill_event = await audit_writer.append(
            session,
            AuditEventDraft(
                event_type="fill.observed",
                entity_ref=f"intent:{intent.intent_id}",
                redacted_payload_ref=None,
                source_hash=result.result_hash,
                causal_parent_refs=(gate_event.event_hash,),
                evidence_refs=(
                    result.result_hash,
                    _gate_trade_evidence_hash(
                        intent.environment,
                        intent.hashed_account,
                        fill.gate_trade_id,
                    ),
                ),
                occurred_at=_gate_event_datetime(fill.event_time),
            ),
            recorded_at=now,
        )
        fill_event_hashes.append(fill_event.event_hash)
    if protection_generation is not None and new_fills:
        await audit_writer.append(
            session,
            AuditEventDraft(
                event_type="protection.generation.changed",
                entity_ref=f"intent:{intent.intent_id}",
                redacted_payload_ref=None,
                source_hash=result.result_hash,
                causal_parent_refs=tuple(fill_event_hashes),
                evidence_refs=(result.result_hash,),
                occurred_at=now,
            ),
            recorded_at=now,
        )
    return OrderMergeResult(
        exchange_order_id=order.exchange_order_id,
        venue_state=_normalized_order_state(result),
        result_hash=result.result_hash,
        new_fill_ids=tuple(fill.gate_trade_id for fill in new_fills),
        authoritative_owned_quantity=authoritative_owned,
        protection_generation=protection_generation,
    )


async def _current_order_merge_result(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    order: ExchangeOrderRow,
    result: GateOrderResult,
) -> OrderMergeResult:
    return OrderMergeResult(
        exchange_order_id=order.exchange_order_id,
        venue_state=_normalized_order_state(result),
        result_hash=result.result_hash,
        new_fill_ids=(),
        authoritative_owned_quantity=await _authoritative_owned_quantity(
            session,
            intent_id=intent.intent_id,
        ),
        protection_generation=await _current_protection_generation(
            session,
            intent_id=intent.intent_id,
        ),
    )


def _normalized_order_state(result: GateOrderResult) -> VenueOrderState:
    if isinstance(result.venue_state, VenueOrderState):
        return result.venue_state
    if result.disposition is GateOrderDisposition.REJECTED:
        return VenueOrderState.FAILED
    if result.cumulative_fill == result.requested_quantity:
        return VenueOrderState.FILLED
    if result.cumulative_fill > 0:
        return VenueOrderState.PARTIALLY_FILLED
    return VenueOrderState.WORKING


async def _persist_owned_quantity_entries(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    order: ExchangeOrderRow,
    leg: OrderLegRow,
    result: GateOrderResult,
    new_fills: tuple[NormalizedGateFill, ...],
    now: datetime,
) -> None:
    quantity_currency = (
        intent.base_asset
        if result.quantity_unit is VenueQuantityUnit.BASE_ASSET
        else intent.symbol
    )
    if quantity_currency is None:
        raise PersistenceContractError("owned_quantity_currency_required")
    entry = leg.leg_type == OrderLegType.ENTRY.value
    sign = Decimal(1) if entry else Decimal(-1)
    for fill in new_fills:
        quantity = fill.quantity
        if not entry and fill.close_quantity > 0:
            quantity = fill.close_quantity
        session.add(
            _owned_ledger_row(
                intent_id=intent.intent_id,
                source_kind="FILL" if entry else "EXIT",
                source_id=fill.gate_trade_id,
                signed_quantity=sign * quantity,
                currency=quantity_currency,
                now=now,
            )
        )
        if (
            entry
            and result.quantity_unit is VenueQuantityUnit.BASE_ASSET
            and fill.fee_currency == intent.base_asset
            and fill.fee_amount != 0
        ):
            source_kind = "BASE_FEE" if fill.fee_amount > 0 else "BASE_REBATE"
            signed = -abs(fill.fee_amount) if fill.fee_amount > 0 else abs(fill.fee_amount)
            session.add(
                _owned_ledger_row(
                    intent_id=intent.intent_id,
                    source_kind=source_kind,
                    source_id=fill.gate_trade_id,
                    signed_quantity=signed,
                    currency=quantity_currency,
                    now=now,
                )
            )
    if entry and result.quantity_unit is VenueQuantityUnit.BASE_ASSET:
        for cost in result.costs:
            if cost.currency != intent.base_asset or cost.source_ref in result.fill_ids:
                continue
            session.add(
                _owned_ledger_row(
                    intent_id=intent.intent_id,
                    source_kind=(
                        "BASE_FEE"
                        if cost.kind is GateCostKind.FEE
                        else "BASE_REBATE"
                    ),
                    source_id=cost.source_ref,
                    signed_quantity=(
                        -cost.amount
                        if cost.kind is GateCostKind.FEE
                        else cost.amount
                    ),
                    currency=quantity_currency,
                    now=now,
                )
            )


def _owned_ledger_row(
    *,
    intent_id: str,
    source_kind: str,
    source_id: str,
    signed_quantity: Decimal,
    currency: str,
    now: datetime,
) -> OwnedQuantityLedgerRow:
    identity = (
        intent_id
        + ":"
        + source_kind
        + ":"
        + source_id
    )
    return OwnedQuantityLedgerRow(
        ledger_entry_id=str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:owned-quantity-ledger:" + identity,
            )
        ),
        intent_id=intent_id,
        source_kind=source_kind,
        source_id=source_id,
        signed_quantity=signed_quantity,
        currency=currency,
        created_at=now,
    )


async def _authoritative_owned_quantity(
    session: AsyncSession,
    *,
    intent_id: str,
) -> Decimal:
    rows = tuple(
        await session.scalars(
            select(OwnedQuantityLedgerRow).where(
                OwnedQuantityLedgerRow.intent_id == intent_id
            )
        )
    )
    total = sum((_db_decimal(row.signed_quantity) for row in rows), Decimal(0))
    return total


async def _current_protection_generation(
    session: AsyncSession,
    *,
    intent_id: str,
) -> int | None:
    row = await session.scalar(
        select(ProtectionGenerationRow)
        .where(
            ProtectionGenerationRow.intent_id == intent_id,
            ProtectionGenerationRow.state.notin_(("CLOSED", "SUPERSEDED")),
        )
        .with_for_update()
    )
    return None if row is None else row.generation


async def _prepare_pending_stop_replan(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    protection: ProtectionGenerationRow,
    authoritative_owned: Decimal,
    now: datetime,
) -> bool:
    """Supersede proven-unsent STOPs or durably defer an uncertain replacement."""
    pending_id = protection.pending_stop_exchange_order_id
    if pending_id is None:
        return False
    order = await session.get(
        ExchangeOrderRow,
        pending_id,
        with_for_update=True,
    )
    if (
        order is None
        or order.intent_id != intent.intent_id
        or order.leg_id is None
    ):
        raise PersistenceContractError("pending_stop_order_binding_required")
    leg = await session.get(OrderLegRow, order.leg_id, with_for_update=True)
    if (
        leg is None
        or leg.intent_id != intent.intent_id
        or leg.leg_type != OrderLegType.STOP.value
    ):
        raise PersistenceContractError("pending_stop_order_binding_required")
    outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    gate_outbox = next(
        (
            row
            for row in outboxes
            if row.kind == OutboxKind.GATE_ORDER.value
            and row.exchange_order_id == pending_id
        ),
        None,
    )
    if gate_outbox is None:
        raise PersistenceContractError("pending_stop_outbox_binding_required")
    proven_unsent = (
        order.gate_order_id is None
        and gate_outbox.state
        in {OutboxState.PENDING.value, OutboxState.CLAIMED.value}
    )
    safely_poisoned = (
        order.gate_order_id is None
        and gate_outbox.state == OutboxState.POISON.value
        and gate_outbox.poison_reason is not None
        and (
            gate_outbox.poison_reason in SAFE_PROTECTION_POISON_REASONS
            or gate_outbox.poison_reason.startswith("pre_send_")
        )
    )
    if proven_unsent or safely_poisoned:
        gate_outbox.state = OutboxState.POISON.value
        gate_outbox.poison_reason = "superseded_before_send"
        gate_outbox.claim_owner = None
        gate_outbox.claim_until = None
        order.state = VenueOrderState.CANCELLED.value
        order.finish_as = "superseded_before_send"
        order.terminal_at = now
        leg.state = VenueOrderState.CANCELLED.value
        protection.pending_stop_exchange_order_id = None
        protection.updated_at = now
        return False
    if order.state in _TARGET_TERMINAL_STATES:
        protection.pending_stop_exchange_order_id = None
        protection.updated_at = now
        return False

    # The fill/ledger mutation is authoritative even while STOP submission
    # authority is unresolved. Persist the desired quantity and recovery gap,
    # then let reconciliation decide whether this STOP became WORKING.
    protection.protected_quantity = authoritative_owned
    protection.state = "REPLAN_REQUIRED"
    protection.updated_at = now
    await _begin_target_drain(
        session,
        intent=intent,
        protection=protection,
        now=now,
    )
    await _schedule_order_reconciliation(
        session,
        pending_id,
        next_poll_at=now,
    )
    await _latch_intent_critical(
        session,
        intent=intent,
        correlation_material=f"pending-stop:{pending_id}",
        reason="pending_stop_replan_required",
        now=now,
    )
    await _poison_pending_account_exposure(
        session,
        intent=intent,
        reason="critical_execution_latch",
        now=now,
    )
    return True


async def _active_stop_requested_quantity(
    session: AsyncSession,
    protection: ProtectionGenerationRow,
) -> Decimal:
    active_id = protection.active_stop_exchange_order_id
    if active_id is None:
        return _db_decimal(protection.protected_quantity)
    order = await session.get(
        ExchangeOrderRow,
        active_id,
        with_for_update=True,
    )
    if order is None or order.intent_id != protection.intent_id:
        raise PersistenceContractError("active_stop_order_binding_required")
    return _db_decimal(order.requested_venue_quantity)


async def _persist_protection_plan(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    authoritative_owned: Decimal,
    now: datetime,
) -> int | None:
    if authoritative_owned < 0:
        raise PersistenceContractError(
            "negative_owned_quantity_reconciliation_required"
        )
    if authoritative_owned == 0:
        return await _current_protection_generation(
            session,
            intent_id=intent.intent_id,
        )
    payload = await session.scalar(
        select(ManualOrderPayloadRow)
        .where(ManualOrderPayloadRow.intent_id == intent.intent_id)
        .with_for_update()
    )
    if payload is None:
        raise PersistenceContractError("manual_protection_payload_required")
    envelope = _verified_payload_envelope(payload)
    current_row = await session.scalar(
        select(ProtectionGenerationRow)
        .where(
            ProtectionGenerationRow.intent_id == intent.intent_id,
            ProtectionGenerationRow.state.notin_(("CLOSED", "SUPERSEDED")),
        )
        .with_for_update()
    )
    if (
        current_row is not None
        and await _prepare_pending_stop_replan(
            session,
            intent=intent,
            protection=current_row,
            authoritative_owned=authoritative_owned,
            now=now,
        )
    ):
        return current_row.generation
    current_protected_quantity = (
        Decimal(0)
        if current_row is None
        else await _active_stop_requested_quantity(session, current_row)
    )
    current = (
        None
        if current_row is None
        else ProtectionSnapshot(
            intent_id=current_row.intent_id,
            generation=current_row.generation,
            protected_quantity=current_protected_quantity,
            next_exit_sequence=current_row.next_exit_sequence,
            active_stop_exchange_order_id=current_row.active_stop_exchange_order_id,
            pending_stop_exchange_order_id=current_row.pending_stop_exchange_order_id,
            # A critical latch blocks new exposure, not risk-reducing protection.
            latched_critical=False,
        )
    )
    plan = ProtectionCoordinator(intent.intent_id).plan_owned_quantity(
        current,
        intent_id=intent.intent_id,
        authoritative_owned=authoritative_owned,
        target_count=len(envelope.preview.targets),
        quantity_quantum=envelope.preview.venue_quantity_quantum,
        quantity_unit=envelope.preview.venue_quantity_unit,
    )
    if (
        current_row is not None
        and current_protected_quantity == plan.desired_quantity
        and (
            current_row.active_stop_exchange_order_id is not None
            or current_row.pending_stop_exchange_order_id is not None
        )
    ):
        await _resume_target_replacement(
            session,
            intent=intent,
            now=now,
        )
        return current_row.generation
    targets_installable = (
        intent.market_type == MarketType.PERPETUAL.value
        and len(plan.target_quantities) == len(envelope.preview.targets)
    )
    stop_exchange_order_id = await _persist_protection_order_plan(
        session,
        intent=intent,
        envelope=envelope,
        plan=plan,
        now=now,
    )
    if current_row is None:
        current_row = ProtectionGenerationRow(
            protection_generation_id=str(
                uuid5(
                    NAMESPACE_URL,
                    "money-pipe:protection-generation:"
                    f"{intent.intent_id}:{plan.generation}",
                )
            ),
            intent_id=intent.intent_id,
            generation=plan.generation,
            owner_kind="LOCAL_RECOVERY",
            state="PENDING_STOP",
            lease_owner=None,
            fencing_token=0,
            lease_until=None,
            protected_quantity=plan.desired_quantity,
            stop_trigger=envelope.preview.stop_price,
            quantity_unit=plan.quantity_unit.value,
            next_exit_sequence=1,
            active_stop_exchange_order_id=None,
            pending_stop_exchange_order_id=stop_exchange_order_id,
            target_revision=1 if targets_installable else 0,
            target_state=(
                "CREATING"
                if targets_installable
                else (
                    "CLOSED"
                    if intent.market_type == MarketType.SPOT.value
                    else "NONE"
                )
            ),
            target_sized_quantity=(
                plan.desired_quantity if targets_installable else Decimal(0)
            ),
            updated_at=now,
        )
        session.add(current_row)
    else:
        current_row.protected_quantity = plan.desired_quantity
        current_row.stop_trigger = envelope.preview.stop_price
        current_row.quantity_unit = plan.quantity_unit.value
        current_row.pending_stop_exchange_order_id = stop_exchange_order_id
        current_row.state = "REPLACING" if plan.create_before_cancel else "PENDING_STOP"
        current_row.next_exit_sequence += 1
        current_row.updated_at = now
        if (
            current_row.target_revision > 0
            and current_row.target_state != "CLOSED"
        ):
            await _begin_target_drain(
                session,
                intent=intent,
                protection=current_row,
                now=now,
            )
    return plan.generation


async def _enqueue_exact_protection_cancel(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    exchange_order_id: str,
    replacement_exchange_order_id: str | None,
    now: datetime,
) -> None:
    payload = await session.scalar(
        select(ManualOrderPayloadRow)
        .where(ManualOrderPayloadRow.intent_id == intent.intent_id)
        .with_for_update()
    )
    if payload is None:
        raise PersistenceContractError("protection_cancel_context_required")
    outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    if any(
        row.kind == OutboxKind.GATE_CANCEL.value
        and row.exchange_order_id == exchange_order_id
        for row in outboxes
    ):
        return
    identity = hashlib.sha256(
        (
            "PROTECTION_CANCEL_V2|"
            + intent.intent_id
            + "|"
            + exchange_order_id
            + "|"
            + (replacement_exchange_order_id or "DRAIN_TO_ZERO")
        ).encode("utf-8")
    ).hexdigest()
    next_sequence = 1 + max(
        (row.submission_sequence for row in outboxes),
        default=-1,
    )
    session.add(
        _outbox_row(
            OutboxMessage.pending(
                outbox_id=str(
                    uuid5(
                        NAMESPACE_URL,
                        "money-pipe:protection-cancel:" + identity,
                    )
                ),
                intent_id=intent.intent_id,
                idempotency_key="protect-cancel-" + identity,
                kind=OutboxKind.GATE_CANCEL,
                payload_ref=payload.payload_ref,
                exposure_increasing=False,
                authority=AuthorityEpochs(
                    intent.execution_attestation_id,
                    intent.live_epoch,
                    intent.risk_policy_epoch,
                ),
                created_at=now,
                next_retry_at=now,
                exchange_order_id=exchange_order_id,
                submission_sequence=next_sequence,
            )
        )
    )


async def _drain_protection_after_zero(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    completed_order: ExchangeOrderRow,
    now: datetime,
) -> int | None:
    protection = await session.scalar(
        select(ProtectionGenerationRow)
        .where(
            ProtectionGenerationRow.intent_id == intent.intent_id,
            ProtectionGenerationRow.state.notin_(("CLOSED", "SUPERSEDED")),
        )
        .with_for_update()
    )
    if protection is None:
        if intent.state != "LATCHED_CRITICAL":
            _set_intent_state(intent, "COMPLETED", now=now)
        return None
    protection.protected_quantity = Decimal(0)
    protection.state = "DRAINING"
    protection.updated_at = now
    if intent.state != "LATCHED_CRITICAL":
        _set_intent_state(intent, "COMPLETED", now=now)
    await _begin_target_drain(
        session,
        intent=intent,
        protection=protection,
        now=now,
    )
    stop_legs = tuple(
        row
        for row in await session.scalars(
            select(OrderLegRow)
            .where(
                OrderLegRow.intent_id == intent.intent_id,
                OrderLegRow.leg_type == OrderLegType.STOP.value,
            )
            .with_for_update()
        )
        if row.intent_id == intent.intent_id
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_leg_ids = tuple(row.leg_id for row in stop_legs)
    stop_orders = (
        ()
        if not stop_leg_ids
        else tuple(
            row
            for row in await session.scalars(
                select(ExchangeOrderRow)
                .where(ExchangeOrderRow.leg_id.in_(stop_leg_ids))
                .with_for_update()
            )
            if row.leg_id in stop_leg_ids
        )
    )
    outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    leg_by_id = {row.leg_id: row for row in stop_legs}
    tracked = {
        protection.active_stop_exchange_order_id,
        protection.pending_stop_exchange_order_id,
    }
    tracked.discard(None)
    for order in stop_orders:
        if order.exchange_order_id not in tracked:
            continue
        if (
            order.exchange_order_id == completed_order.exchange_order_id
            or order.state in _TARGET_TERMINAL_STATES
        ):
            if (
                protection.active_stop_exchange_order_id
                == order.exchange_order_id
            ):
                protection.active_stop_exchange_order_id = None
            if (
                protection.pending_stop_exchange_order_id
                == order.exchange_order_id
            ):
                protection.pending_stop_exchange_order_id = None
            continue
        gate_outbox = next(
            (
                row
                for row in outboxes
                if row.kind == OutboxKind.GATE_ORDER.value
                and row.exchange_order_id == order.exchange_order_id
            ),
            None,
        )
        if (
            gate_outbox is not None
            and gate_outbox.state
            in {OutboxState.PENDING.value, OutboxState.CLAIMED.value}
            and order.gate_order_id is None
        ):
            gate_outbox.state = OutboxState.POISON.value
            gate_outbox.poison_reason = "position_closed_before_send"
            gate_outbox.claim_owner = None
            gate_outbox.claim_until = None
            order.state = VenueOrderState.CANCELLED.value
            order.finish_as = "position_closed_before_send"
            order.terminal_at = now
            leg = leg_by_id.get(order.leg_id or "")
            if leg is not None:
                leg.state = VenueOrderState.CANCELLED.value
            if (
                protection.active_stop_exchange_order_id
                == order.exchange_order_id
            ):
                protection.active_stop_exchange_order_id = None
            if (
                protection.pending_stop_exchange_order_id
                == order.exchange_order_id
            ):
                protection.pending_stop_exchange_order_id = None
            continue
        if order.gate_order_id is not None:
            await _enqueue_exact_protection_cancel(
                session,
                intent=intent,
                exchange_order_id=order.exchange_order_id,
                replacement_exchange_order_id=None,
                now=now,
            )
        else:
            await _schedule_order_reconciliation(
                session,
                order.exchange_order_id,
                next_poll_at=now,
            )
    if (
        protection.active_stop_exchange_order_id is None
        and protection.pending_stop_exchange_order_id is None
        and protection.target_state in {"NONE", "CLOSED"}
    ):
        protection.state = "CLOSED"
    return protection.generation


async def _persist_protection_order_plan(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    envelope: ManualPreSendEnvelope,
    plan: ProtectionPlan,
    now: datetime,
) -> str:
    existing_legs = tuple(
        await session.scalars(
            select(OrderLegRow)
            .where(OrderLegRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    existing_outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    existing_attempts = tuple(
        await session.scalars(
            select(ExitAttemptRow)
            .where(
                ExitAttemptRow.intent_id == intent.intent_id,
                ExitAttemptRow.protection_generation == plan.generation,
            )
            .with_for_update()
        )
    )
    next_stop_index = 1 + max(
        (
            row.leg_index
            for row in existing_legs
            if row.leg_type == OrderLegType.STOP.value
        ),
        default=-1,
    )
    next_exit_sequence = 1 + max(
        (row.sequence for row in existing_attempts),
        default=-1,
    )
    next_submission_sequence = 1 + max(
        (row.submission_sequence for row in existing_outboxes),
        default=-1,
    )
    side = (
        OrderSide.SELL
        if intent.direction == "LONG"
        else OrderSide.BUY
    )
    environment = Environment(intent.environment.lower())
    registry = LogicalSubmissionRegistry()
    authority = AuthorityEpochs(
        intent.execution_attestation_id,
        intent.live_epoch,
        intent.risk_policy_epoch,
    )

    stop_identity = registry.register(
        LogicalSubmission(
            environment=environment,
            hashed_subaccount=intent.hashed_account,
            intent_id=intent.intent_id,
            leg_type=OrderLegType.STOP,
            leg_index=next_stop_index,
            protection_generation=plan.generation,
            exit_attempt_sequence=next_exit_sequence,
            action=SubmissionAction.CLOSE,
            side=side,
            quantized_price=envelope.preview.stop_price,
            quantized_quantity=plan.desired_quantity,
        )
    )
    stop_leg_id = str(
        uuid5(NAMESPACE_URL, "money-pipe:protection-leg:" + stop_identity.full_hash)
    )
    stop_attempt_id = str(
        uuid5(
            NAMESPACE_URL,
            "money-pipe:protection-exit-attempt:" + stop_identity.full_hash,
        )
    )
    stop_order_id = str(
        uuid5(
            NAMESPACE_URL,
            "money-pipe:protection-exchange-order:" + stop_identity.full_hash,
        )
    )
    session.add(
        OrderLegRow(
            leg_id=stop_leg_id,
            intent_id=intent.intent_id,
            leg_type=OrderLegType.STOP.value,
            leg_index=next_stop_index,
            requested_quantity=plan.desired_quantity,
            filled_quantity=Decimal(0),
            exited_quantity=Decimal(0),
            owned_quantity=Decimal(0),
            state="PLANNED",
            target_revision=None,
        )
    )
    session.add(
        ExitAttemptRow(
            exit_attempt_id=stop_attempt_id,
            intent_id=intent.intent_id,
            protection_generation=plan.generation,
            sequence=next_exit_sequence,
            state="ARMED",
            authoritative_owned_quantity=plan.desired_quantity,
            requested_quantity=plan.desired_quantity,
            request_fingerprint=stop_identity.full_hash,
            quantity_unit=plan.quantity_unit.value,
            reduce_only=plan.reduce_only,
        )
    )
    session.add(
        _protection_exchange_order_row(
            intent,
            identity=stop_identity,
            exchange_order_id=stop_order_id,
            leg_id=stop_leg_id,
            exit_attempt_id=stop_attempt_id,
            quantity_unit=plan.quantity_unit,
            quanto_multiplier=(
                Decimal(1)
                if envelope.preview.futures_execution_terms is None
                else envelope.preview.futures_execution_terms.quanto_multiplier
            ),
            now=now,
        )
    )
    session.add(
        _outbox_row(
            OutboxMessage.pending(
                outbox_id=str(
                    uuid5(
                        NAMESPACE_URL,
                        "money-pipe:protection-outbox:" + stop_identity.full_hash,
                    )
                ),
                intent_id=intent.intent_id,
                idempotency_key="protect-stop-" + stop_identity.full_hash.removeprefix("sha256:"),
                kind=OutboxKind.GATE_ORDER,
                payload_ref=envelope.payload_ref,
                exposure_increasing=False,
                authority=authority,
                created_at=now,
                next_retry_at=now,
                exchange_order_id=stop_order_id,
                submission_sequence=next_submission_sequence,
            )
        )
    )

    prior_targets_exist = any(
        row.leg_type == OrderLegType.TARGET.value
        for row in existing_legs
    )
    if (
        intent.market_type == MarketType.PERPETUAL.value
        and not prior_targets_exist
        and len(plan.target_quantities) == len(envelope.preview.targets)
    ):
        await _persist_target_revision(
            session,
            intent=intent,
            envelope=envelope,
            protection_generation=plan.generation,
            target_revision=1,
            target_quantities=plan.target_quantities,
            now=now,
        )
    return stop_order_id


async def _persist_target_revision(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    envelope: ManualPreSendEnvelope,
    protection_generation: int,
    target_revision: int,
    target_quantities: tuple[Decimal, ...],
    now: datetime,
) -> None:
    """Persist one deterministic perpetual target revision in one transaction."""
    if (
        intent.market_type != MarketType.PERPETUAL.value
        or target_revision <= 0
        or not target_quantities
        or len(target_quantities) > len(envelope.preview.targets)
    ):
        raise PersistenceContractError("valid_perpetual_target_revision_required")
    existing_legs = tuple(
        await session.scalars(
            select(OrderLegRow)
            .where(OrderLegRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    revision_legs = tuple(
        row
        for row in existing_legs
        if row.leg_type == OrderLegType.TARGET.value
        and row.target_revision == target_revision
    )
    if revision_legs:
        if tuple(row.requested_quantity for row in revision_legs) != target_quantities:
            raise PersistenceContractError("target_revision_identity_conflict")
        return
    existing_outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    next_target_index = 1 + max(
        (
            row.leg_index
            for row in existing_legs
            if row.leg_type == OrderLegType.TARGET.value
        ),
        default=-1,
    )
    next_submission_sequence = 1 + max(
        (row.submission_sequence for row in existing_outboxes),
        default=-1,
    )
    side = OrderSide.SELL if intent.direction == "LONG" else OrderSide.BUY
    environment = Environment(intent.environment.lower())
    authority = AuthorityEpochs(
        intent.execution_attestation_id,
        intent.live_epoch,
        intent.risk_policy_epoch,
    )
    multiplier = (
        Decimal(1)
        if envelope.preview.futures_execution_terms is None
        else envelope.preview.futures_execution_terms.quanto_multiplier
    )
    registry = LogicalSubmissionRegistry()
    for offset, (price, quantity) in enumerate(
        zip(
            envelope.preview.targets[: len(target_quantities)],
            target_quantities,
            strict=True,
        )
    ):
        identity = registry.register(
            LogicalSubmission(
                environment=environment,
                hashed_subaccount=intent.hashed_account,
                intent_id=intent.intent_id,
                leg_type=OrderLegType.TARGET,
                leg_index=next_target_index + offset,
                protection_generation=protection_generation,
                exit_attempt_sequence=None,
                action=SubmissionAction.CLOSE,
                side=side,
                quantized_price=price,
                quantized_quantity=quantity,
            )
        )
        leg_id = str(
            uuid5(NAMESPACE_URL, "money-pipe:protection-leg:" + identity.full_hash)
        )
        exchange_order_id = str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:protection-exchange-order:" + identity.full_hash,
            )
        )
        session.add(
            OrderLegRow(
                leg_id=leg_id,
                intent_id=intent.intent_id,
                leg_type=OrderLegType.TARGET.value,
                leg_index=next_target_index + offset,
                requested_quantity=quantity,
                filled_quantity=Decimal(0),
                exited_quantity=Decimal(0),
                owned_quantity=Decimal(0),
                state="PLANNED",
                target_revision=target_revision,
            )
        )
        session.add(
            _protection_exchange_order_row(
                intent,
                identity=identity,
                exchange_order_id=exchange_order_id,
                leg_id=leg_id,
                exit_attempt_id=None,
                quantity_unit=VenueQuantityUnit.CONTRACT,
                quanto_multiplier=multiplier,
                now=now,
            )
        )
        session.add(
            _outbox_row(
                OutboxMessage.pending(
                    outbox_id=str(
                        uuid5(
                            NAMESPACE_URL,
                            "money-pipe:protection-outbox:" + identity.full_hash,
                        )
                    ),
                    intent_id=intent.intent_id,
                    idempotency_key=(
                        "protect-target-" + identity.full_hash.removeprefix("sha256:")
                    ),
                    kind=OutboxKind.GATE_ORDER,
                    payload_ref=envelope.payload_ref,
                    exposure_increasing=False,
                    authority=authority,
                    created_at=now,
                    next_retry_at=now,
                    exchange_order_id=exchange_order_id,
                    submission_sequence=next_submission_sequence + offset,
                )
            )
        )


async def _begin_target_drain(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    protection: ProtectionGenerationRow,
    now: datetime,
) -> None:
    """Fence one old target revision and persist exact per-order cancels."""
    if protection.target_revision <= 0:
        protection.target_state = (
            "CLOSED"
            if intent.market_type == MarketType.SPOT.value
            else "NONE"
        )
        protection.target_sized_quantity = Decimal(0)
        protection.updated_at = now
        return
    protection.target_state = "DRAINING"
    protection.updated_at = now
    payload = await session.scalar(
        select(ManualOrderPayloadRow)
        .where(ManualOrderPayloadRow.intent_id == intent.intent_id)
        .with_for_update()
    )
    if payload is None:
        raise PersistenceContractError("manual_protection_payload_required")
    legs = tuple(
        row
        for row in await session.scalars(
            select(OrderLegRow)
            .where(
                OrderLegRow.intent_id == intent.intent_id,
                OrderLegRow.leg_type == OrderLegType.TARGET.value,
                OrderLegRow.target_revision == protection.target_revision,
            )
            .with_for_update()
        )
        if row.intent_id == intent.intent_id
        and row.leg_type == OrderLegType.TARGET.value
        and row.target_revision == protection.target_revision
    )
    leg_ids = tuple(row.leg_id for row in legs)
    orders = (
        ()
        if not leg_ids
        else tuple(
            row
            for row in await session.scalars(
                select(ExchangeOrderRow)
                .where(ExchangeOrderRow.leg_id.in_(leg_ids))
                .with_for_update()
            )
            if row.leg_id in leg_ids
        )
    )
    outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    leg_by_id = {row.leg_id: row for row in legs}
    existing_cancel_ids = {
        row.exchange_order_id
        for row in outboxes
        if row.kind == OutboxKind.GATE_CANCEL.value
    }
    authority = AuthorityEpochs(
        intent.execution_attestation_id,
        intent.live_epoch,
        intent.risk_policy_epoch,
    )
    next_sequence = 1 + max(
        (row.submission_sequence for row in outboxes),
        default=-1,
    )
    for offset, order in enumerate(orders):
        leg = leg_by_id.get(order.leg_id or "")
        if leg is None:
            raise PersistenceContractError("target_revision_order_binding_required")
        gate_outbox = next(
            (
                row
                for row in outboxes
                if row.kind == OutboxKind.GATE_ORDER.value
                and row.exchange_order_id == order.exchange_order_id
            ),
            None,
        )
        if (
            gate_outbox is not None
            and gate_outbox.state
            in {OutboxState.PENDING.value, OutboxState.CLAIMED.value}
            and order.gate_order_id is None
        ):
            gate_outbox.state = OutboxState.POISON.value
            gate_outbox.poison_reason = "target_revision_superseded"
            gate_outbox.claim_owner = None
            gate_outbox.claim_until = None
            order.state = VenueOrderState.CANCELLED.value
            order.finish_as = "superseded_before_send"
            order.terminal_at = now
            leg.state = "CANCELLED"
            continue
        if (
            order.state in _TARGET_TERMINAL_STATES
            or order.gate_order_id is None
            or order.exchange_order_id in existing_cancel_ids
        ):
            continue
        cancel_identity = hashlib.sha256(
            (
                "TARGET_CANCEL_V1|"
                + intent.intent_id
                + "|"
                + str(protection.generation)
                + "|"
                + str(protection.target_revision)
                + "|"
                + order.exchange_order_id
            ).encode("ascii")
        ).hexdigest()
        session.add(
            _outbox_row(
                OutboxMessage.pending(
                    outbox_id=str(
                        uuid5(
                            NAMESPACE_URL,
                            "money-pipe:target-cancel:" + cancel_identity,
                        )
                    ),
                    intent_id=intent.intent_id,
                    idempotency_key="target-cancel-" + cancel_identity,
                    kind=OutboxKind.GATE_CANCEL,
                    payload_ref=payload.payload_ref,
                    exposure_increasing=False,
                    authority=authority,
                    created_at=now,
                    next_retry_at=now,
                    exchange_order_id=order.exchange_order_id,
                    submission_sequence=next_sequence + offset,
                )
            )
        )


async def _merge_authoritative_position_receipt(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    prior: GatePositionReceiptApplicationRow | None,
    receipt: GatePositionReceipt,
    now: datetime,
) -> TargetPositionReceiptMergeResult:
    """Apply a verified position read without claiming externally owned quantity."""
    _require_position_receipt_intent_binding(intent, receipt)
    if prior is not None:
        if (
            prior.source_sequence == receipt.source_sequence
            and prior.receipt_hash == receipt.receipt_hash
        ):
            if not _position_receipt_application_matches(prior, receipt):
                raise PersistenceContractError(
                    "position_receipt_application_corrupt"
                )
            quantity = _db_decimal(prior.venue_position_quantity)
            return TargetPositionReceiptMergeResult(
                receipt_hash=receipt.receipt_hash,
                source_sequence=receipt.source_sequence,
                venue_position_quantity=quantity,
                target_revision=prior.applied_target_revision,
                applied=False,
                duplicate=True,
                rebuilt=quantity > 0,
            )
        if prior.source_sequence == receipt.source_sequence:
            raise PersistenceContractError(
                "position_receipt_sequence_conflict"
            )
        if receipt.source_sequence < prior.source_sequence:
            raise PersistenceContractError("position_receipt_stale_sequence")
        if prior.receipt_hash == receipt.receipt_hash:
            raise PersistenceContractError(
                "position_receipt_sequence_conflict"
            )

    protection = await session.scalar(
        select(ProtectionGenerationRow)
        .where(
            ProtectionGenerationRow.intent_id == intent.intent_id,
            ProtectionGenerationRow.state.notin_(("CLOSED", "SUPERSEDED")),
        )
        .with_for_update()
    )
    if protection is None:
        raise PersistenceContractError("active_protection_generation_required")
    if protection.intent_id != intent.intent_id:
        raise PersistenceContractError("protection_intent_mismatch")
    if (
        protection.target_state != "DRAINING"
        or protection.target_revision <= 0
    ):
        return _deferred_position_receipt(receipt, protection.target_revision)

    drain_ready, freshness_cutoff = await _target_drain_receipt_cutoff(
        session,
        intent=intent,
        protection=protection,
    )
    if (
        not drain_ready
        or freshness_cutoff is None
        or receipt.observed_at < freshness_cutoff
        or receipt.observed_at > now
    ):
        return _deferred_position_receipt(receipt, protection.target_revision)

    venue_quantity = receipt.venue_position_quantity
    if venue_quantity == 0:
        protection.target_state = "CLOSED"
        protection.target_sized_quantity = Decimal(0)
        protection.updated_at = now
        _persist_position_receipt_application(
            session,
            prior=prior,
            intent=intent,
            receipt=receipt,
            target_revision=protection.target_revision,
            now=now,
        )
        return TargetPositionReceiptMergeResult(
            receipt_hash=receipt.receipt_hash,
            source_sequence=receipt.source_sequence,
            venue_position_quantity=venue_quantity,
            target_revision=protection.target_revision,
            applied=True,
            duplicate=False,
            rebuilt=False,
        )

    if intent.state in _TARGET_REBUILD_BLOCKED_INTENT_STATES:
        return _deferred_position_receipt(receipt, protection.target_revision)
    intent_owned = await _intent_owned_contract_quantity(
        session,
        intent=intent,
    )
    if intent_owned is None or intent_owned <= 0:
        return _deferred_position_receipt(receipt, protection.target_revision)
    target_quantity = min(venue_quantity, intent_owned)
    if target_quantity <= 0:
        return _deferred_position_receipt(receipt, protection.target_revision)
    if not await _authoritative_working_stop_matches_position(
        session,
        intent=intent,
        protection=protection,
        receipt=receipt,
        protected_quantity=target_quantity,
        now=now,
    ):
        return _deferred_position_receipt(receipt, protection.target_revision)

    payload = await session.scalar(
        select(ManualOrderPayloadRow)
        .where(ManualOrderPayloadRow.intent_id == intent.intent_id)
        .with_for_update()
    )
    if payload is None:
        raise PersistenceContractError("manual_protection_payload_required")
    envelope = _verified_payload_envelope(payload)
    if (
        envelope.intent_id != intent.intent_id
        or envelope.environment.value.casefold()
        != str(intent.environment).casefold()
        or envelope.market is not MarketType.PERPETUAL
        or envelope.market.value != intent.market_type
        or envelope.symbol != intent.symbol
        or envelope.direction.value != intent.direction
        or envelope.preview.venue_quantity_unit
        is not VenueQuantityUnit.CONTRACT
        or not envelope.preview.targets
    ):
        raise PersistenceContractError("position_receipt_payload_binding_mismatch")
    plan = ProtectionCoordinator(intent.intent_id).plan_owned_quantity(
        ProtectionSnapshot(
            intent_id=intent.intent_id,
            generation=protection.generation,
            protected_quantity=target_quantity,
            next_exit_sequence=protection.next_exit_sequence,
            active_stop_exchange_order_id=(
                protection.active_stop_exchange_order_id
            ),
            pending_stop_exchange_order_id=None,
            latched_critical=False,
        ),
        intent_id=intent.intent_id,
        authoritative_owned=target_quantity,
        target_count=len(envelope.preview.targets),
        quantity_quantum=envelope.preview.venue_quantity_quantum,
        quantity_unit=VenueQuantityUnit.CONTRACT,
    )
    next_revision = protection.target_revision + 1
    await _persist_target_revision(
        session,
        intent=intent,
        envelope=envelope,
        protection_generation=protection.generation,
        target_revision=next_revision,
        target_quantities=plan.target_quantities,
        now=now,
    )
    protection.target_revision = next_revision
    protection.target_state = "CREATING"
    protection.target_sized_quantity = target_quantity
    protection.updated_at = now
    _persist_position_receipt_application(
        session,
        prior=prior,
        intent=intent,
        receipt=receipt,
        target_revision=next_revision,
        now=now,
    )
    return TargetPositionReceiptMergeResult(
        receipt_hash=receipt.receipt_hash,
        source_sequence=receipt.source_sequence,
        venue_position_quantity=venue_quantity,
        target_revision=next_revision,
        applied=True,
        duplicate=False,
        rebuilt=True,
    )


def _require_position_receipt_intent_binding(
    intent: OrderIntentRow,
    receipt: GatePositionReceipt,
) -> None:
    if receipt.environment.value.casefold() != str(intent.environment).casefold():
        raise PersistenceContractError(
            "position_receipt_environment_mismatch"
        )
    if receipt.hashed_account != intent.hashed_account:
        raise PersistenceContractError("position_receipt_account_mismatch")
    if (
        receipt.market_type is not MarketType.PERPETUAL
        or intent.market_type != MarketType.PERPETUAL.value
    ):
        raise PersistenceContractError("position_receipt_market_mismatch")
    if receipt.symbol != intent.symbol:
        raise PersistenceContractError("position_receipt_symbol_mismatch")
    if receipt.side.value != intent.direction:
        raise PersistenceContractError("position_receipt_side_mismatch")
    if receipt.quantity_unit is not VenueQuantityUnit.CONTRACT:
        raise PersistenceContractError("position_receipt_unit_mismatch")


def _position_receipt_application_matches(
    row: GatePositionReceiptApplicationRow,
    receipt: GatePositionReceipt,
) -> bool:
    return (
        row.environment == receipt.environment.value.upper()
        and row.hashed_account == receipt.hashed_account
        and row.market_type == receipt.market_type.value
        and row.symbol == receipt.symbol
        and row.side == receipt.side.value
        and _db_decimal(row.venue_position_quantity)
        == receipt.venue_position_quantity
        and row.quantity_unit == receipt.quantity_unit.value
        and row.observed_at == receipt.observed_at
        and row.source_hash == receipt.source_hash
        and row.source_sequence == receipt.source_sequence
        and row.receipt_hash == receipt.receipt_hash
        and row.applied_target_revision >= 0
    )


def _persist_position_receipt_application(
    session: AsyncSession,
    *,
    prior: GatePositionReceiptApplicationRow | None,
    intent: OrderIntentRow,
    receipt: GatePositionReceipt,
    target_revision: int,
    now: datetime,
) -> None:
    values = {
        "environment": receipt.environment.value.upper(),
        "hashed_account": receipt.hashed_account,
        "market_type": receipt.market_type.value,
        "symbol": receipt.symbol,
        "side": receipt.side.value,
        "venue_position_quantity": receipt.venue_position_quantity,
        "quantity_unit": receipt.quantity_unit.value,
        "observed_at": receipt.observed_at,
        "source_hash": receipt.source_hash,
        "source_sequence": receipt.source_sequence,
        "receipt_hash": receipt.receipt_hash,
        "applied_target_revision": target_revision,
        "applied_at": now,
    }
    if prior is None:
        session.add(
            GatePositionReceiptApplicationRow(
                intent_id=intent.intent_id,
                **values,
            )
        )
        return
    for name, value in values.items():
        setattr(prior, name, value)


def _deferred_position_receipt(
    receipt: GatePositionReceipt,
    target_revision: int,
) -> TargetPositionReceiptMergeResult:
    return TargetPositionReceiptMergeResult(
        receipt_hash=receipt.receipt_hash,
        source_sequence=receipt.source_sequence,
        venue_position_quantity=receipt.venue_position_quantity,
        target_revision=target_revision,
        applied=False,
        duplicate=False,
        rebuilt=False,
    )


async def _target_drain_receipt_cutoff(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    protection: ProtectionGenerationRow,
) -> tuple[bool, datetime | None]:
    """Return the latest durable old-target terminal/cancel observation."""
    if protection.target_state != "DRAINING":
        return False, None
    legs = tuple(
        row
        for row in await session.scalars(
            select(OrderLegRow)
            .where(
                OrderLegRow.intent_id == intent.intent_id,
                OrderLegRow.leg_type == OrderLegType.TARGET.value,
                OrderLegRow.target_revision == protection.target_revision,
            )
            .with_for_update()
        )
        if row.intent_id == intent.intent_id
        and row.leg_type == OrderLegType.TARGET.value
        and row.target_revision == protection.target_revision
    )
    if not legs:
        return False, None
    leg_ids = tuple(row.leg_id for row in legs)
    orders = tuple(
        row
        for row in await session.scalars(
            select(ExchangeOrderRow)
            .where(ExchangeOrderRow.leg_id.in_(leg_ids))
            .with_for_update()
        )
        if row.leg_id in leg_ids
    )
    if len(orders) != len(legs):
        return False, None
    outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    cutoff_candidates = [
        protection.updated_at,
    ]
    for order in orders:
        related = tuple(
            row
            for row in outboxes
            if row.exchange_order_id == order.exchange_order_id
        )
        cancels = tuple(
            row
            for row in related
            if row.kind == OutboxKind.GATE_CANCEL.value
        )
        if any(
            row.state != OutboxState.ACKED.value or row.acked_at is None
            for row in cancels
        ):
            return False, None
        if (
            order.gate_order_id is not None
            and order.state != VenueOrderState.FILLED.value
            and not cancels
        ):
            return False, None
        if any(
            row.kind == OutboxKind.GATE_ORDER.value
            and row.state
            not in {OutboxState.ACKED.value, OutboxState.POISON.value}
            for row in related
        ):
            return False, None
        if order.state not in _TARGET_TERMINAL_STATES or order.terminal_at is None:
            return False, None
        cutoff_candidates.append(order.terminal_at)
        cutoff_candidates.extend(row.acked_at for row in cancels)
        if order.gate_order_id is not None:
            reconciliation = await session.get(
                OrderReconciliationRow,
                order.exchange_order_id,
                with_for_update=True,
            )
            if reconciliation is None or reconciliation.completed_at is None:
                return False, None
            cutoff_candidates.append(reconciliation.completed_at)
    complete = tuple(value for value in cutoff_candidates if value is not None)
    if not complete:
        return False, None
    return True, max(complete)


async def _intent_owned_contract_quantity(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
) -> Decimal | None:
    """Return a locked intent-only quantity proof or fail closed on ambiguity."""
    rows = tuple(
        await session.scalars(
            select(OwnedQuantityLedgerRow)
            .where(OwnedQuantityLedgerRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    if not rows:
        return None
    total = Decimal(0)
    entry_seen = False
    for row in rows:
        quantity = _db_decimal(row.signed_quantity)
        if (
            row.intent_id != intent.intent_id
            or row.currency != intent.symbol
            or row.source_kind not in {"FILL", "EXIT"}
            or (row.source_kind == "FILL" and quantity <= 0)
            or (row.source_kind == "EXIT" and quantity >= 0)
        ):
            return None
        if row.source_kind == "FILL":
            entry_seen = True
        total += quantity
    if not entry_seen or total < 0:
        return None
    return total


async def _authoritative_working_stop_matches_position(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    protection: ProtectionGenerationRow,
    receipt: GatePositionReceipt,
    protected_quantity: Decimal,
    now: datetime,
) -> bool:
    """Require the exact current STOP and its latest authoritative WORKING read."""
    active_id = protection.active_stop_exchange_order_id
    if (
        protection.state != "ACTIVE"
        or active_id is None
        or protection.pending_stop_exchange_order_id is not None
        or protection.quantity_unit != VenueQuantityUnit.CONTRACT.value
        or _db_decimal(protection.protected_quantity) != protected_quantity
    ):
        return False
    order = await session.get(
        ExchangeOrderRow,
        active_id,
        with_for_update=True,
    )
    if (
        order is None
        or order.intent_id != intent.intent_id
        or order.leg_id is None
    ):
        return False
    leg = await session.get(
        OrderLegRow,
        order.leg_id,
        with_for_update=True,
    )
    expected_side = (
        OrderSide.SELL.value
        if receipt.side is PositionDirection.LONG
        else OrderSide.BUY.value
    )
    if (
        leg is None
        or leg.intent_id != intent.intent_id
        or leg.leg_type != OrderLegType.STOP.value
        or leg.target_revision is not None
        or leg.state != VenueOrderState.WORKING.value
        or _db_decimal(leg.requested_quantity) != protected_quantity
        or order.gate_order_id is None
        or order.side != expected_side
        or order.action != SubmissionAction.CLOSE.value
        or order.venue_quantity_unit != VenueQuantityUnit.CONTRACT.value
        or order.state != VenueOrderState.WORKING.value
        or _db_decimal(order.requested_venue_quantity) != protected_quantity
        or _db_decimal(order.cumulative_venue_fill) != 0
        or order.terminal_at is not None
        or order.last_reconciled_at is None
    ):
        return False
    update = await session.scalar(
        select(ExchangeOrderUpdateRow)
        .where(ExchangeOrderUpdateRow.exchange_order_id == active_id)
        .order_by(ExchangeOrderUpdateRow.exchange_version.desc())
        .with_for_update()
        .limit(1)
    )
    if (
        update is None
        or update.exchange_order_id != active_id
        or update.evidence_source
        != OrderEvidenceSource.AUTHORITATIVE_READ.value
        or update.state != VenueOrderState.WORKING.value
        or update.exchange_version != order.version
        or _db_decimal(update.cumulative_fill)
        != _db_decimal(order.cumulative_venue_fill)
        or update.event_at != order.last_reconciled_at
        or update.event_at < receipt.observed_at
        or update.event_at > now
        or not isinstance(update.result_hash, str)
        or not is_canonical_sha256_reference(update.result_hash)
    ):
        return False
    outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    return any(
        row.kind == OutboxKind.GATE_ORDER.value
        and row.exchange_order_id == active_id
        and row.state == OutboxState.ACKED.value
        for row in outboxes
    )


async def _advance_target_replacement_if_safe(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    protection: ProtectionGenerationRow,
    envelope: ManualPreSendEnvelope,
    now: datetime,
) -> bool:
    """Rebuild only after every old target cancel and terminal fill read is durable."""
    if protection.target_state != "DRAINING":
        return False
    legs = tuple(
        row
        for row in await session.scalars(
            select(OrderLegRow)
            .where(
                OrderLegRow.intent_id == intent.intent_id,
                OrderLegRow.leg_type == OrderLegType.TARGET.value,
                OrderLegRow.target_revision == protection.target_revision,
            )
            .with_for_update()
        )
        if row.intent_id == intent.intent_id
        and row.leg_type == OrderLegType.TARGET.value
        and row.target_revision == protection.target_revision
    )
    leg_ids = tuple(row.leg_id for row in legs)
    orders = (
        ()
        if not leg_ids
        else tuple(
            row
            for row in await session.scalars(
                select(ExchangeOrderRow)
                .where(ExchangeOrderRow.leg_id.in_(leg_ids))
                .with_for_update()
            )
            if row.leg_id in leg_ids
        )
    )
    outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    if len(orders) != len(legs):
        return False
    for order in orders:
        related = tuple(
            row for row in outboxes if row.exchange_order_id == order.exchange_order_id
        )
        if any(
            row.kind == OutboxKind.GATE_CANCEL.value
            and row.state != OutboxState.ACKED.value
            for row in related
        ):
            return False
        if any(
            row.kind == OutboxKind.GATE_ORDER.value
            and row.state
            not in {OutboxState.ACKED.value, OutboxState.POISON.value}
            for row in related
        ):
            return False
        if order.state not in _TARGET_TERMINAL_STATES:
            return False
        if order.gate_order_id is not None:
            reconciliation = await session.get(
                OrderReconciliationRow,
                order.exchange_order_id,
                with_for_update=True,
            )
            if reconciliation is None or reconciliation.completed_at is None:
                return False
    if (
        intent.market_type == MarketType.SPOT.value
        or intent.state in _TARGET_REBUILD_BLOCKED_INTENT_STATES
    ):
        protection.target_state = "CLOSED"
        protection.target_sized_quantity = Decimal(0)
        protection.updated_at = now
        return True
    owned = await _authoritative_owned_quantity(
        session,
        intent_id=intent.intent_id,
    )
    if owned < 0:
        await _latch_intent_critical(
            session,
            intent=intent,
            correlation_material=f"target-drain:{protection.protection_generation_id}",
            reason="negative_owned_quantity",
            now=now,
        )
        await _poison_pending_account_exposure(
            session,
            intent=intent,
            reason="critical_execution_latch",
            now=now,
        )
        return False
    if owned == 0:
        protection.target_state = "CLOSED"
        protection.target_sized_quantity = Decimal(0)
        protection.updated_at = now
        return True
    # An order/fill reconciliation does not prove current venue position size.
    # Keep the revision drained until an explicit position reconciliation lane
    # supplies that evidence.
    return False


async def _mark_target_revision_active_if_ready(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    protection: ProtectionGenerationRow,
    now: datetime,
) -> bool:
    if protection.target_state not in {"CREATING", "ACTIVE"}:
        return False
    legs = tuple(
        row
        for row in await session.scalars(
            select(OrderLegRow)
            .where(
                OrderLegRow.intent_id == intent.intent_id,
                OrderLegRow.leg_type == OrderLegType.TARGET.value,
                OrderLegRow.target_revision == protection.target_revision,
            )
            .with_for_update()
        )
        if row.intent_id == intent.intent_id
        and row.leg_type == OrderLegType.TARGET.value
        and row.target_revision == protection.target_revision
    )
    if not legs:
        return False
    leg_ids = tuple(row.leg_id for row in legs)
    orders = tuple(
        row
        for row in await session.scalars(
            select(ExchangeOrderRow)
            .where(ExchangeOrderRow.leg_id.in_(leg_ids))
            .with_for_update()
        )
        if row.leg_id in leg_ids
    )
    outboxes = tuple(
        await session.scalars(
            select(OutboxMessageRow)
            .where(OutboxMessageRow.intent_id == intent.intent_id)
            .with_for_update()
        )
    )
    if len(orders) != len(legs):
        return False
    order_states = {order.state for order in orders}
    if (
        any(
            state in _TARGET_TERMINAL_STATES
            and state != VenueOrderState.FILLED.value
            for state in order_states
        )
        or order_states == {VenueOrderState.FILLED.value}
    ):
        protection.target_state = "DRAINING"
        protection.updated_at = now
        return False
    if any(state not in _TARGET_ACTIVE_ORDER_STATES for state in order_states):
        return False
    for order in orders:
        gate_outbox = next(
            (
                row
                for row in outboxes
                if row.kind == OutboxKind.GATE_ORDER.value
                and row.exchange_order_id == order.exchange_order_id
            ),
            None,
        )
        if (
            gate_outbox is None
            or gate_outbox.state != OutboxState.ACKED.value
        ):
            return False
    protection.target_state = "ACTIVE"
    protection.updated_at = now
    return True


async def _resume_target_replacement(
    session: AsyncSession,
    *,
    intent: OrderIntentRow,
    now: datetime,
) -> bool:
    protection = await session.scalar(
        select(ProtectionGenerationRow)
        .where(
            ProtectionGenerationRow.intent_id == intent.intent_id,
            ProtectionGenerationRow.state.notin_(("CLOSED", "SUPERSEDED")),
        )
        .with_for_update()
    )
    if protection is None or protection.target_state != "DRAINING":
        return False
    await _begin_target_drain(
        session,
        intent=intent,
        protection=protection,
        now=now,
    )
    payload = await session.scalar(
        select(ManualOrderPayloadRow)
        .where(ManualOrderPayloadRow.intent_id == intent.intent_id)
        .with_for_update()
    )
    if payload is None:
        raise PersistenceContractError("manual_protection_payload_required")
    return await _advance_target_replacement_if_safe(
        session,
        intent=intent,
        protection=protection,
        envelope=_verified_payload_envelope(payload),
        now=now,
    )


async def _resume_one_target_replacement(
    session: AsyncSession,
    *,
    now: datetime,
) -> bool:
    """Give every dispatcher poll a durable restart path for one drain."""
    seed = await session.scalar(
        select(ProtectionGenerationRow)
        .where(ProtectionGenerationRow.target_state == "DRAINING")
        .order_by(
            ProtectionGenerationRow.updated_at,
            ProtectionGenerationRow.protection_generation_id,
        )
        .limit(1)
    )
    if seed is None or seed.target_state != "DRAINING":
        return False
    intent = await session.get(OrderIntentRow, seed.intent_id)
    if intent is None:
        raise PersistenceContractError("intent_not_found")
    await _lock_account_for_intent(session, intent.intent_id)
    return await _resume_target_replacement(
        session,
        intent=intent,
        now=now,
    )


def _protection_exchange_order_row(
    intent: OrderIntentRow,
    *,
    identity: object,
    exchange_order_id: str,
    leg_id: str,
    exit_attempt_id: str | None,
    quantity_unit: VenueQuantityUnit,
    quanto_multiplier: Decimal,
    now: datetime,
) -> ExchangeOrderRow:
    submission_identity = identity
    submission = submission_identity.submission
    return ExchangeOrderRow(
        exchange_order_id=exchange_order_id,
        intent_id=intent.intent_id,
        leg_id=leg_id,
        exit_attempt_id=exit_attempt_id,
        client_text=submission_identity.client_text,
        logical_submission_hash=submission_identity.full_hash,
        logical_submission_bytes=submission_identity.canonical_bytes,
        gate_order_id=None,
        side=submission.side.value,
        action=submission.action.value,
        price=submission.quantized_price,
        requested_venue_quantity=submission.quantized_quantity,
        venue_quantity_unit=quantity_unit.value,
        quanto_multiplier=quanto_multiplier,
        venue_state="CREATED",
        cumulative_venue_fill=Decimal(0),
        finish_as=None,
        terminal_at=None,
        last_reconciled_at=None,
        version=0,
        created_at=now,
    )


async def _activate_pending_stop_if_working(
    session: AsyncSession,
    *,
    order: ExchangeOrderRow,
    venue_state: VenueOrderState,
    now: datetime,
) -> None:
    protection = await session.scalar(
        select(ProtectionGenerationRow)
        .where(
            or_(
                ProtectionGenerationRow.pending_stop_exchange_order_id
                == order.exchange_order_id,
                ProtectionGenerationRow.active_stop_exchange_order_id
                == order.exchange_order_id,
            )
        )
        .with_for_update()
    )
    if protection is None or order.exchange_order_id not in {
        protection.active_stop_exchange_order_id,
        protection.pending_stop_exchange_order_id,
    }:
        return
    if venue_state.value in _TARGET_TERMINAL_STATES:
        if (
            protection.pending_stop_exchange_order_id
            == order.exchange_order_id
        ):
            protection.pending_stop_exchange_order_id = None
        if protection.active_stop_exchange_order_id == order.exchange_order_id:
            protection.active_stop_exchange_order_id = None
        protection.state = (
            "CLOSED"
            if (
                protection.protected_quantity == 0
                and protection.target_state in {"NONE", "CLOSED"}
            )
            else "PENDING_STOP"
        )
        protection.updated_at = now
        return
    if venue_state not in {
        VenueOrderState.WORKING,
        VenueOrderState.PARTIALLY_FILLED,
    }:
        return
    if (
        protection.pending_stop_exchange_order_id
        != order.exchange_order_id
    ):
        return
    prior_active = protection.active_stop_exchange_order_id
    protection.active_stop_exchange_order_id = order.exchange_order_id
    protection.pending_stop_exchange_order_id = None
    protection.state = "ACTIVE"
    protection.updated_at = now
    desired_quantity = _db_decimal(protection.protected_quantity)
    requires_latest_rearm = (
        desired_quantity > 0
        and _db_decimal(order.requested_venue_quantity) != desired_quantity
    )
    intent: OrderIntentRow | None = None
    if (
        prior_active is not None
        and prior_active != order.exchange_order_id
    ):
        payload = await session.scalar(
            select(ManualOrderPayloadRow).where(
                ManualOrderPayloadRow.intent_id == order.intent_id
            )
        )
        intent = await session.get(OrderIntentRow, order.intent_id)
        if payload is None or intent is None:
            raise PersistenceContractError("protection_cancel_context_required")
        await _enqueue_exact_protection_cancel(
            session,
            intent=intent,
            exchange_order_id=prior_active,
            replacement_exchange_order_id=order.exchange_order_id,
            now=now,
        )
    if requires_latest_rearm:
        if intent is None:
            intent = await session.get(OrderIntentRow, order.intent_id)
        if intent is None:
            raise PersistenceContractError("intent_not_found")
        await _persist_protection_plan(
            session,
            intent=intent,
            authoritative_owned=desired_quantity,
            now=now,
        )


def _gate_trade_evidence_hash(
    environment: str,
    hashed_account: str,
    gate_trade_id: str,
) -> str:
    canonical = (
        "GATE_TRADE_EVIDENCE_V1|"
        + environment
        + "|"
        + hashed_account
        + "|"
        + gate_trade_id
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _exchange_order_state(result: GateOrderResult) -> str:
    if isinstance(result.venue_state, VenueOrderState):
        return result.venue_state.value
    if result.venue_state in (
        GateVenueState.FAILED,
        GateVenueState.HTTP_REJECTED,
        GateVenueState.SIGNING_REJECTED,
    ):
        return "FAILED"
    if result.cumulative_fill == result.requested_quantity:
        return "FILLED"
    if result.cumulative_fill > 0:
        return "PARTIALLY_FILLED"
    return "WORKING"


def _fill_row(
    fill: NormalizedGateFill,
    *,
    intent: OrderIntentRow,
    order: ExchangeOrderRow,
    now: datetime,
) -> FillRow:
    return FillRow(
        fill_id=str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:gate-fill:"
                + intent.environment
                + ":"
                + intent.hashed_account
                + ":"
                + fill.gate_trade_id,
            )
        ),
        environment=intent.environment,
        hashed_account=intent.hashed_account,
        gate_trade_id=fill.gate_trade_id,
        exchange_order_id=order.exchange_order_id,
        intent_id=intent.intent_id,
        price=fill.price,
        quantity=fill.quantity,
        fee_amount=fill.fee_amount,
        fee_currency=fill.fee_currency,
        event_at=_gate_event_datetime(fill.event_time),
        received_at=now,
    )


def _fill_matches_gate_result(
    row: FillRow,
    fill: NormalizedGateFill,
    *,
    intent: OrderIntentRow,
    order: ExchangeOrderRow,
) -> bool:
    return (
        row.environment == intent.environment
        and row.hashed_account == intent.hashed_account
        and row.gate_trade_id == fill.gate_trade_id
        and row.exchange_order_id == order.exchange_order_id
        and row.intent_id == intent.intent_id
        and row.price == fill.price
        and row.quantity == fill.quantity
        and row.fee_amount == fill.fee_amount
        and row.fee_currency == fill.fee_currency
        and row.event_at == _gate_event_datetime(fill.event_time)
    )


def _gate_event_datetime(value: Decimal) -> datetime:
    try:
        whole_seconds = int(value)
        microseconds = int((value - Decimal(whole_seconds)) * Decimal(1_000_000))
        return datetime.fromtimestamp(whole_seconds, tz=UTC) + timedelta(
            microseconds=microseconds
        )
    except OverflowError, OSError, ValueError:
        raise PersistenceContractError("gate_fill_event_time_out_of_range") from None


def _mark_outbox_acked(
    row: OutboxMessageRow,
    external_reference: str,
    *,
    now: datetime,
) -> None:
    row.state = OutboxState.ACKED.value
    row.acked_at = now
    row.external_reference = external_reference


async def _advance_intent_after_gate_accept(
    session: AsyncSession,
    intent: OrderIntentRow,
    current: OutboxMessageRow,
    siblings: tuple[OutboxMessageRow, ...],
    *,
    result: GateOrderResult,
    now: datetime,
) -> None:
    del current, result
    if intent.state == "LATCHED_CRITICAL":
        return
    total_requested = Decimal(0)
    total_filled = Decimal(0)
    for sibling in siblings:
        if sibling.exchange_order_id is None:
            raise PersistenceContractError("linked_exchange_order_required")
        order = await session.get(
            ExchangeOrderRow,
            sibling.exchange_order_id,
            with_for_update=True,
        )
        if order is None or order.intent_id != intent.intent_id or order.leg_id is None:
            raise PersistenceContractError("linked_exchange_order_required")
        leg = await session.get(OrderLegRow, order.leg_id, with_for_update=True)
        if leg is None or leg.intent_id != intent.intent_id:
            raise PersistenceContractError("linked_order_leg_required")
        total_requested += leg.requested_quantity
        total_filled += leg.filled_quantity
    partially_filled = Decimal(0) < total_filled < total_requested
    _set_intent_state(
        intent,
        "PARTIALLY_FILLED" if partially_filled else "WORKING",
        now=now,
    )


async def _has_prior_accepted_exposure(
    session: AsyncSession,
    current: OutboxMessageRow,
    siblings: tuple[OutboxMessageRow, ...],
) -> bool:
    for sibling in siblings:
        if sibling.submission_sequence >= current.submission_sequence:
            continue
        if sibling.state != OutboxState.ACKED.value or sibling.exchange_order_id is None:
            continue
        order = await session.get(
            ExchangeOrderRow,
            sibling.exchange_order_id,
            with_for_update=True,
        )
        if order is None or order.intent_id != current.intent_id:
            raise PersistenceContractError("linked_exchange_order_required")
        if order.gate_order_id is not None or order.state in (
            "WORKING",
            "PARTIALLY_FILLED",
            "FILLED",
        ):
            return True
        if order.leg_id is not None:
            leg = await session.get(OrderLegRow, order.leg_id, with_for_update=True)
            if leg is None or leg.intent_id != current.intent_id:
                raise PersistenceContractError("linked_order_leg_required")
            if leg.owned_quantity > 0:
                return True
    return False


async def _repair_poisoned_stop_before_send(
    session: AsyncSession,
    *,
    row: OutboxMessageRow,
    intent: OrderIntentRow,
    reservation: RiskReservationRow | None,
    order: ExchangeOrderRow,
    reason: str,
    now: datetime,
) -> None:
    """Retain the original poison evidence while restoring the STOP safety lane."""
    protection = await session.scalar(
        select(ProtectionGenerationRow)
        .where(
            ProtectionGenerationRow.intent_id == intent.intent_id,
            ProtectionGenerationRow.state.notin_(("CLOSED", "SUPERSEDED")),
        )
        .with_for_update()
    )
    proven_pre_send = reason.startswith("pre_send_") or reason in {
        "authority_epoch_mismatch",
        "stale_target_revision",
        "unsafe_protection_order",
    }
    order.finish_as = reason
    order.terminal_at = now
    if proven_pre_send:
        row.poison_reason = "stop_superseded_before_send"
    else:
        await _schedule_order_reconciliation(
            session,
            order.exchange_order_id,
            next_poll_at=now,
        )
    if protection is not None:
        if (
            protection.pending_stop_exchange_order_id
            == order.exchange_order_id
        ):
            protection.pending_stop_exchange_order_id = None
        if protection.active_stop_exchange_order_id == order.exchange_order_id:
            protection.active_stop_exchange_order_id = None
        protection.state = (
            "ACTIVE"
            if protection.active_stop_exchange_order_id is not None
            else "REPLAN_REQUIRED"
        )
        protection.updated_at = now
        await _begin_target_drain(
            session,
            intent=intent,
            protection=protection,
            now=now,
        )

    owned = await _authoritative_owned_quantity(
        session,
        intent_id=intent.intent_id,
    )
    if owned < 0:
        await _latch_intent_critical(
            session,
            intent=intent,
            correlation_material=f"stop-poison:{order.exchange_order_id}",
            reason="negative_owned_quantity",
            now=now,
        )
    elif owned == 0:
        await _drain_protection_after_zero(
            session,
            intent=intent,
            completed_order=order,
            now=now,
        )
    else:
        await _persist_protection_plan(
            session,
            intent=intent,
            authoritative_owned=owned,
            now=now,
        )
    await _latch_intent_critical(
        session,
        intent=intent,
        correlation_material=f"stop-poison:{order.exchange_order_id}",
        reason="stop_pre_send_poisoned",
        now=now,
    )
    await _poison_pending_account_exposure(
        session,
        intent=intent,
        reason="critical_execution_latch",
        now=now,
    )
    _preserve_submitted_reservation(reservation)


async def _poison_exposure_attempt(
    session: AsyncSession,
    row: OutboxMessageRow,
    *,
    reason: str,
    now: datetime,
) -> None:
    await _lock_account_for_intent(session, row.intent_id)
    if not _is_linked_gate_order(row):
        row.state = OutboxState.POISON.value
        row.poison_reason = reason
        row.claim_owner = None
        row.claim_until = None
        await _fail_exposure_intent(session, row, now=now)
        reservation = await session.scalar(
            select(RiskReservationRow)
            .where(RiskReservationRow.intent_id == row.intent_id)
            .with_for_update()
        )
        if reservation is not None and reservation.state == "ACTIVE":
            reservation.state = "RELEASED"
            reservation.released_at = now
        return

    intent, reservation, order, leg, siblings = await _lock_gate_context(session, row)
    if leg.leg_type == OrderLegType.STOP.value:
        row.state = OutboxState.POISON.value
        row.poison_reason = reason
        row.claim_owner = None
        row.claim_until = None
        order.state = "FAILED" if leg.owned_quantity == 0 else "PARTIALLY_FILLED"
        order.version += 1
        leg.state = "FAILED" if leg.owned_quantity == 0 else "PARTIALLY_FILLED"
        await _repair_poisoned_stop_before_send(
            session,
            row=row,
            intent=intent,
            reservation=reservation,
            order=order,
            reason=reason,
            now=now,
        )
        return
    prior_exposure = await _has_prior_accepted_exposure(session, row, siblings)
    if (
        reservation.state == "SUBMITTED"
        or order.gate_order_id is not None
        or leg.owned_quantity > 0
    ):
        prior_exposure = True
    row.state = OutboxState.POISON.value
    row.poison_reason = reason
    row.claim_owner = None
    row.claim_until = None
    order.state = "FAILED" if leg.owned_quantity == 0 else "PARTIALLY_FILLED"
    order.version += 1
    leg.state = "FAILED" if leg.owned_quantity == 0 else "PARTIALLY_FILLED"
    await _terminate_later_gate_siblings(
        session,
        row,
        siblings,
        now=now,
        poison_reason="sibling_gate_blocked",
    )
    if prior_exposure:
        _set_intent_state(intent, "PAUSED", now=now)
        _preserve_submitted_reservation(reservation)
    else:
        _set_intent_state(intent, "FAILED", now=now)
        _release_reservation(reservation, now=now)


async def _terminate_later_gate_siblings(
    session: AsyncSession,
    current: OutboxMessageRow,
    siblings: tuple[OutboxMessageRow, ...],
    *,
    now: datetime,
    poison_reason: str = "sibling_gate_rejected",
) -> None:
    if not current.exposure_increasing:
        return
    for sibling in siblings:
        if sibling.submission_sequence <= current.submission_sequence:
            continue
        if not sibling.exposure_increasing:
            continue
        if sibling.state in (
            OutboxState.UNKNOWN_IN_FLIGHT.value,
            OutboxState.ACKED.value,
        ):
            raise PersistenceContractError("later_gate_submission_already_exposed")
        if sibling.state != OutboxState.POISON.value:
            sibling.state = OutboxState.POISON.value
            sibling.poison_reason = poison_reason
            sibling.claim_owner = None
            sibling.claim_until = None
        if sibling.exchange_order_id is None:
            raise PersistenceContractError("linked_exchange_order_required")
        order = await session.get(
            ExchangeOrderRow,
            sibling.exchange_order_id,
            with_for_update=True,
        )
        if order is None or order.intent_id != current.intent_id or order.leg_id is None:
            raise PersistenceContractError("linked_exchange_order_required")
        leg = await session.get(OrderLegRow, order.leg_id, with_for_update=True)
        if leg is None or leg.intent_id != current.intent_id:
            raise PersistenceContractError("linked_order_leg_required")
        order.state = "FAILED"
        order.version += 1
        leg.state = "FAILED"


def _set_intent_state(intent: OrderIntentRow, state: str, *, now: datetime) -> None:
    if intent.state != state:
        intent.state = state
        intent.version += 1
        intent.updated_at = now


def _preserve_submitted_reservation(reservation: RiskReservationRow | None) -> None:
    if reservation is None:
        raise PersistenceContractError("risk_reservation_not_found")
    if reservation.state == "RELEASED":
        raise PersistenceContractError("released_reservation_cannot_be_submitted")
    reservation.state = "SUBMITTED"
    reservation.released_at = None


def _release_reservation(
    reservation: RiskReservationRow | None,
    *,
    now: datetime,
) -> None:
    if reservation is None:
        raise PersistenceContractError("risk_reservation_not_found")
    if reservation.state == "SUBMITTED":
        raise PersistenceContractError("submitted_reservation_cannot_be_released")
    reservation.state = "RELEASED"
    reservation.released_at = now


def _snapshot_with_reserved_exposure(
    snapshot: RiskSnapshot,
    reservations: tuple[RiskReservationRow, ...],
) -> RiskSnapshot:
    worst_losses = tuple(max(row.planned_loss, row.gap_stressed_loss) for row in reservations)
    return RiskSnapshot(
        aggregate_open_risk=snapshot.aggregate_open_risk + sum(worst_losses, Decimal(0)),
        spot_budget=snapshot.spot_budget
        + sum((row.spot_budget for row in reservations), Decimal(0)),
        futures_margin=snapshot.futures_margin
        + sum((row.futures_margin for row in reservations), Decimal(0)),
        futures_notional=snapshot.futures_notional
        + sum((row.futures_notional for row in reservations), Decimal(0)),
        manual_intents=snapshot.manual_intents + len(reservations),
        external_or_orphaned=snapshot.external_or_orphaned,
        daily_loss=snapshot.daily_loss,
        drawdown=snapshot.drawdown,
    )


def _payload_row(
    intent: OrderIntentRecord,
    envelope: ManualPreSendEnvelope,
) -> ManualOrderPayloadRow:
    canonical = envelope.to_canonical_bytes()
    return ManualOrderPayloadRow(
        payload_ref=envelope.payload_ref,
        intent_id=intent.intent_id,
        payload_hash=envelope.payload_hash,
        canonical_payload=canonical,
        created_at=intent.created_at,
    )


def _execution_control_row(
    envelope: ManualPreSendEnvelope,
    *,
    live_state: str,
) -> ExecutionControlRow:
    return ExecutionControlRow(
        execution_control_id=str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:execution-control:"
                f"{envelope.environment.value}:{envelope.hashed_account}",
            )
        ),
        environment=envelope.environment.value,
        hashed_account=envelope.hashed_account,
        execution_attestation_id=envelope.authority.execution_attestation_id,
        live_state=live_state,
        live_epoch=envelope.authority.live_epoch,
        risk_policy_epoch=envelope.authority.risk_policy_epoch,
        state=ExecutionControlState.RUNNING.value,
        incident_epoch=0,
        reason="initialized",
        version=0,
        updated_at=envelope.preview.created_at,
    )


def _reservation_row(
    intent: OrderIntentRecord,
    envelope: ManualPreSendEnvelope,
) -> RiskReservationRow:
    request = envelope.risk_request
    return RiskReservationRow(
        reservation_id=envelope.reservation_id,
        intent_id=intent.intent_id,
        preview_id=envelope.preview_id,
        environment=envelope.environment.value,
        hashed_account=envelope.hashed_account,
        market_type=envelope.market.value,
        owner_key=(request.base_asset if envelope.market.value == "SPOT" else request.symbol),
        planned_loss=request.planned_loss,
        gap_stressed_loss=request.gap_stressed_loss,
        spot_budget=request.spot_budget,
        futures_margin=request.futures_margin,
        futures_notional=request.futures_notional,
        leverage=request.leverage,
        state="ACTIVE",
        created_at=intent.created_at,
        released_at=None,
    )


def _manual_leg_id(gate_leg: ManualGateLeg) -> str:
    return str(
        uuid5(
            NAMESPACE_URL,
            "money-pipe:manual-leg:" + gate_leg.identity.full_hash,
        )
    )


def _manual_exchange_order_id(gate_leg: ManualGateLeg) -> str:
    return str(
        uuid5(
            NAMESPACE_URL,
            "money-pipe:manual-exchange-order:" + gate_leg.identity.full_hash,
        )
    )


def _order_leg_row(
    intent: OrderIntentRecord,
    gate_leg: ManualGateLeg,
    *,
    leg_id: str,
) -> OrderLegRow:
    submission = gate_leg.identity.submission
    return OrderLegRow(
        leg_id=leg_id,
        intent_id=intent.intent_id,
        leg_type=submission.leg_type.value,
        leg_index=gate_leg.index,
        requested_quantity=submission.quantized_quantity,
        filled_quantity=Decimal(0),
        exited_quantity=Decimal(0),
        owned_quantity=Decimal(0),
        state="PLANNED",
    )


def _exchange_order_row(
    intent: OrderIntentRecord,
    gate_leg: ManualGateLeg,
    *,
    exchange_order_id: str,
    leg_id: str,
) -> ExchangeOrderRow:
    identity = gate_leg.identity
    submission = identity.submission
    return ExchangeOrderRow(
        exchange_order_id=exchange_order_id,
        intent_id=intent.intent_id,
        leg_id=leg_id,
        exit_attempt_id=None,
        client_text=identity.client_text,
        logical_submission_hash=identity.full_hash,
        logical_submission_bytes=identity.canonical_bytes,
        gate_order_id=None,
        side=submission.side.value,
        action=submission.action.value,
        price=submission.quantized_price,
        quantity=submission.quantized_quantity,
        state="CREATED",
        version=0,
        created_at=intent.created_at,
    )


def _reservation_matches(
    row: RiskReservationRow,
    reservation_id: str,
    preview_id: str,
    request: RiskRequest,
    envelope: ManualPreSendEnvelope,
) -> bool:
    return (
        row.state in ("ACTIVE", "SUBMITTED")
        and row.reservation_id == reservation_id == envelope.reservation_id
        and row.intent_id == envelope.intent_id
        and row.preview_id == preview_id == envelope.preview_id
        and row.environment == envelope.environment.value
        and row.hashed_account == envelope.hashed_account
        and row.market_type == request.market.value
        and request == envelope.risk_request
        and row.owner_key
        == (request.base_asset if request.market.value == "SPOT" else request.symbol)
        and row.planned_loss == request.planned_loss
        and row.gap_stressed_loss == request.gap_stressed_loss
        and row.spot_budget == request.spot_budget
        and row.futures_margin == request.futures_margin
        and row.futures_notional == request.futures_notional
        and row.leverage == request.leverage
    )


def _verified_payload_envelope(row: ManualOrderPayloadRow) -> ManualPreSendEnvelope:
    try:
        envelope = ManualPreSendEnvelope.from_canonical_bytes(bytes(row.canonical_payload))
        envelope.verify(expected_payload_hash=row.payload_hash)
        if envelope.payload_ref != row.payload_ref or envelope.intent_id != row.intent_id:
            raise PreSendError("persisted_payload_binding_mismatch")
    except PreSendError, TypeError, ValueError:
        raise PersistenceContractError("persisted_payload_corrupt") from None
    return envelope


def _persisted_gate_mutation(
    order: ExchangeOrderRow,
    *,
    intent: OrderIntentRow,
    payload: ManualOrderPayloadRow,
) -> PersistedGateMutation:
    try:
        raw = json.loads(bytes(order.logical_submission_bytes).decode("utf-8"))
        if (
            not isinstance(raw, list)
            or len(raw) != 12
            or raw[0] != "LOGICAL_SUBMISSION_V1"
        ):
            raise ValueError
        submission = LogicalSubmission(
            environment=Environment(raw[1]),
            hashed_subaccount=raw[2],
            intent_id=raw[3],
            leg_type=OrderLegType(raw[4]),
            leg_index=raw[5],
            protection_generation=raw[6],
            exit_attempt_sequence=raw[7],
            action=SubmissionAction(raw[8]),
            side=OrderSide(raw[9]),
            quantized_price=(
                None if raw[10] is None else decimal_from(raw[10])
            ),
            quantized_quantity=decimal_from(raw[11]),
        )
        identity = LogicalSubmissionRegistry().register(submission)
        envelope = _verified_payload_envelope(payload)
        multiplier = (
            Decimal(1)
            if order.quanto_multiplier is None
            else _db_decimal(order.quanto_multiplier)
        )
        if (
            identity.canonical_bytes != bytes(order.logical_submission_bytes)
            or identity.full_hash != order.logical_submission_hash
            or identity.client_text != order.client_text
            or submission.intent_id != order.intent_id
            or submission.intent_id != intent.intent_id
            or submission.hashed_subaccount != intent.hashed_account
            or submission.environment.value.upper() != intent.environment
            or submission.side.value != order.side
            or submission.action.value != order.action
            or submission.quantized_price != order.price
            or submission.quantized_quantity
            != _db_decimal(order.requested_venue_quantity)
            or payload.intent_id != intent.intent_id
            or envelope.payload_ref != payload.payload_ref
            or envelope.intent_id != intent.intent_id
            or envelope.market.value != intent.market_type
            or envelope.symbol != intent.symbol
            or envelope.direction.value != intent.direction
        ):
            raise ValueError
        return PersistedGateMutation(
            payload_ref=payload.payload_ref,
            exchange_order_id=order.exchange_order_id,
            intent_id=intent.intent_id,
            market=MarketType(intent.market_type),
            symbol=intent.symbol,
            direction=PositionDirection(intent.direction),
            identity=identity,
            quantity_unit=VenueQuantityUnit(order.venue_quantity_unit),
            quanto_multiplier=multiplier,
            gate_order_id=order.gate_order_id,
        )
    except Exception:
        raise PersistenceContractError("persisted_gate_mutation_corrupt") from None


def _intent_row(
    intent: OrderIntentRecord,
) -> OrderIntentRow:  # pragma: no cover - PostgreSQL adapter mapping
    return OrderIntentRow(
        intent_id=intent.intent_id,
        correlation_id=intent.correlation_id,
        source_type=intent.source_type,
        environment=intent.environment,
        hashed_account=intent.hashed_account,
        market_type=intent.market_type,
        symbol=intent.symbol,
        base_asset=intent.base_asset,
        direction=intent.direction,
        state=intent.state,
        budget_usdt=decimal_from(intent.budget_usdt),
        planned_loss=decimal_from(intent.planned_loss),
        strategy_version_id=intent.strategy_version_id,
        dataset_snapshot_id=intent.dataset_snapshot_id,
        risk_policy_id=intent.risk_policy_id,
        execution_attestation_id=intent.execution_attestation_id,
        live_epoch=intent.live_epoch,
        risk_policy_epoch=intent.risk_policy_epoch,
        version=0,
        created_at=intent.created_at,
        updated_at=intent.created_at,
    )


def _outbox_row(
    message: OutboxMessage,
) -> OutboxMessageRow:  # pragma: no cover - PostgreSQL adapter mapping
    return OutboxMessageRow(
        outbox_id=message.outbox_id,
        intent_id=message.intent_id,
        exchange_order_id=message.exchange_order_id,
        submission_sequence=message.submission_sequence,
        idempotency_key=message.idempotency_key,
        kind=message.kind.value,
        payload_ref=message.payload_ref,
        exposure_increasing=message.exposure_increasing,
        execution_attestation_id=message.execution_attestation_id,
        live_epoch=message.live_epoch,
        risk_policy_epoch=message.risk_policy_epoch,
        state=message.state.value,
        claim_owner=message.claim_owner,
        fencing_token=message.fencing_token,
        claim_until=message.claim_until,
        attempt=message.attempt,
        next_retry_at=message.next_retry_at,
        fixed_request_expiry=message.fixed_request_expiry,
        request_started_at=message.request_started_at,
        created_at=message.created_at,
        acked_at=message.acked_at,
        external_reference=message.external_reference,
        poison_reason=message.poison_reason,
    )


def _message_from_row(
    row: OutboxMessageRow,
) -> OutboxMessage:  # pragma: no cover - PostgreSQL adapter mapping
    return OutboxMessage(
        outbox_id=row.outbox_id,
        intent_id=row.intent_id,
        exchange_order_id=row.exchange_order_id,
        submission_sequence=row.submission_sequence,
        idempotency_key=row.idempotency_key,
        kind=OutboxKind(row.kind),
        payload_ref=row.payload_ref,
        exposure_increasing=row.exposure_increasing,
        execution_attestation_id=row.execution_attestation_id,
        live_epoch=row.live_epoch,
        risk_policy_epoch=row.risk_policy_epoch,
        state=OutboxState(row.state),
        claim_owner=row.claim_owner,
        fencing_token=row.fencing_token,
        claim_until=row.claim_until,
        attempt=row.attempt,
        next_retry_at=row.next_retry_at,
        fixed_request_expiry=row.fixed_request_expiry,
        request_started_at=row.request_started_at,
        created_at=row.created_at,
        acked_at=row.acked_at,
        external_reference=row.external_reference,
        poison_reason=row.poison_reason,
    )


def _row_authority(
    row: OutboxMessageRow,
) -> AuthorityEpochs:  # pragma: no cover - PostgreSQL adapter mapping
    return AuthorityEpochs(
        row.execution_attestation_id,
        row.live_epoch,
        row.risk_policy_epoch,
    )


def _require_row_claim(
    row: OutboxMessageRow,
    claim: OutboxClaim,
    now: datetime,
) -> None:  # pragma: no cover - PostgreSQL row-lock validation
    if (
        row.state != OutboxState.CLAIMED.value
        or row.claim_owner != claim.claim_owner
        or row.fencing_token != claim.fencing_token
        or row.claim_until is None
        or row.claim_until <= now
    ):
        raise StaleClaimError("stale_claim")


def _require_utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except TypeError, ValueError:
        raise PersistenceContractError("utc_datetime_required") from None


def _db_decimal(value: object) -> Decimal:
    """Accept SQL NUMERIC Decimal values while keeping non-finite data fail-closed."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise PersistenceContractError("finite_persisted_decimal_required")
        return value
    try:
        return decimal_from(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise PersistenceContractError("finite_persisted_decimal_required") from None
