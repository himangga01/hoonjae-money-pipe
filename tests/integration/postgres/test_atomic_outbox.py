"""Real PostgreSQL atomicity and fencing checks for the operational repository."""

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from money_pipe.execution.outbox import AuthorityEpochs, OutboxKind, OutboxMessage, StaleClaimError
from money_pipe.persistence.base import Base
from money_pipe.persistence.models import OrderIntentRow, RiskPolicyVersionRow
from money_pipe.persistence.repository import (
    OrderIntentRecord,
    SqlAlchemyOutboxRepository,
    UnitOfWork,
)

DATABASE_URL = os.environ.get("MONEY_PIPE_DATABASE_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.skipif(
        DATABASE_URL is None,
        reason="controlled PostgreSQL service is not configured",
    ),
]

T0 = datetime(2026, 7, 17, tzinfo=UTC)
AUTHORITY = AuthorityEpochs("sha256:" + "d" * 64, 2, 4)


@pytest.fixture
async def database_engine() -> AsyncIterator[AsyncEngine]:
    assert DATABASE_URL is not None
    schema = f"test_money_pipe_{uuid4().hex}"
    admin = create_async_engine(DATABASE_URL)
    async with admin.begin() as connection:
        await connection.execute(CreateSchema(schema))

    engine = create_async_engine(
        DATABASE_URL,
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True))
        await admin.dispose()


def intent(sequence: int) -> OrderIntentRecord:
    base_asset = "ETH" if sequence == 2 else "BTC"
    return OrderIntentRecord(
        intent_id=f"018f1e2d-3c4b-7a69-aa01-{sequence:012d}",
        correlation_id=f"018f1e2d-3c4b-7a69-aa02-{sequence:012d}",
        source_type="MANUAL",
        environment="TESTNET",
        hashed_account="sha256:" + "e" * 64,
        market_type="SPOT",
        symbol=f"{base_asset}_USDT",
        base_asset=base_asset,
        direction="LONG",
        budget_usdt="100.00",
        planned_loss="1.00",
        risk_policy_id=f"018f1e2d-3c4b-7a69-aa03-{sequence:012d}",
        execution_attestation_id=AUTHORITY.execution_attestation_id,
        live_epoch=AUTHORITY.live_epoch,
        risk_policy_epoch=AUTHORITY.risk_policy_epoch,
        created_at=T0,
    )


def outbox(sequence: int, *, idempotency_key: str) -> OutboxMessage:
    return OutboxMessage.pending(
        outbox_id=f"018f1e2d-3c4b-7a69-ab01-{sequence:012d}",
        intent_id=intent(sequence).intent_id,
        idempotency_key=idempotency_key,
        kind=OutboxKind.GATE_ORDER,
        payload_ref=f"payload:018f1e2d-3c4b-7a69-ab02-{sequence:012d}",
        exposure_increasing=True,
        authority=AUTHORITY,
        created_at=T0,
        next_retry_at=T0,
    )


async def seed_risk_policies(
    sessions: async_sessionmaker,
    *sequences: int,
) -> None:
    async with sessions() as session, session.begin():
        for sequence in sequences:
            session.add(
                RiskPolicyVersionRow(
                    risk_policy_id=intent(sequence).risk_policy_id,
                    content_hash="sha256:" + f"{sequence:064x}",
                    environment="TESTNET",
                    created_at=T0,
                )
            )


async def test_intent_and_outbox_rollback_as_one_transaction(database_engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(database_engine, expire_on_commit=False)
    await seed_risk_policies(sessions, 1, 2)
    unit_of_work = UnitOfWork(sessions)
    await unit_of_work.save_intent_with_outbox(intent(1), outbox(1, idempotency_key="same-key"))

    with pytest.raises(IntegrityError):
        await unit_of_work.save_intent_with_outbox(intent(2), outbox(2, idempotency_key="same-key"))

    async with sessions() as session:
        persisted = await session.scalar(
            select(OrderIntentRow).where(OrderIntentRow.intent_id == intent(2).intent_id)
        )
    assert persisted is None


async def test_stale_claim_cannot_prepare_after_postgresql_takeover(
    database_engine: AsyncEngine,
) -> None:
    sessions = async_sessionmaker(database_engine, expire_on_commit=False)
    await seed_risk_policies(sessions, 3)
    unit_of_work = UnitOfWork(sessions)
    await unit_of_work.save_intent_with_outbox(intent(3), outbox(3, idempotency_key="takeover"))
    repository = SqlAlchemyOutboxRepository(sessions)

    stale = await repository.claim_next("worker-a", now=T0, lease=timedelta(seconds=1))
    assert stale is not None
    fresh = await repository.claim_next(
        "worker-b", now=T0 + timedelta(seconds=2), lease=timedelta(seconds=10)
    )
    assert fresh is not None

    with pytest.raises(StaleClaimError):
        await repository.prepare_unknown_in_flight(
            stale,
            current_authority=AUTHORITY,
            now=T0 + timedelta(seconds=2),
            fixed_request_expiry=T0 + timedelta(seconds=30),
        )
