"""Atomic intent/outbox unit of work and fenced PostgreSQL outbox repository."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_pipe.domain.values import decimal_from, ensure_utc
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    OutboxClaim,
    OutboxKind,
    OutboxMessage,
    OutboxNotFoundError,
    OutboxState,
    RepositoryUnavailableError,
    SendReceipt,
    StaleClaimError,
)
from money_pipe.persistence.models import OrderIntentRow, OutboxMessageRow


class PersistenceContractError(ValueError):
    """Reject a non-atomic or authority-inconsistent persistence request."""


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
        message: OutboxMessage,
    ) -> None:
        """Commit both rows or let the database roll the whole transaction back."""
        validate_intent_outbox_pair(intent, message)
        async with self._sessions() as session, session.begin():
            session.add(_intent_row(intent))
            session.add(_outbox_row(message))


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
                        )
                    )
                    .order_by(OutboxMessageRow.created_at, OutboxMessageRow.outbox_id)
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
                row = await session.get(
                    OutboxMessageRow,
                    claim.outbox_id,
                    with_for_update=True,
                )
                if row is None:
                    raise OutboxNotFoundError("outbox_not_found")
                _require_row_claim(row, claim, now)
                if row.exposure_increasing and _row_authority(row) != current_authority:
                    row.state = OutboxState.POISON.value
                    row.poison_reason = "authority_epoch_mismatch"
                    row.claim_owner = None
                    row.claim_until = None
                    await session.flush()
                    return None
                row.state = OutboxState.UNKNOWN_IN_FLIGHT.value
                row.fixed_request_expiry = fixed_request_expiry
                await session.flush()
                return _message_from_row(row)
        except OutboxNotFoundError, StaleClaimError:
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
                row.state = OutboxState.ACKED.value
                row.acked_at = now
                row.external_reference = result.external_reference
                await session.flush()
        except OutboxNotFoundError, StaleClaimError:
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
