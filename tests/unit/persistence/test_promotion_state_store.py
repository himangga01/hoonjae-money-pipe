"""승격 epoch와 실행 send fence가 같은 계정 UoW로 연결되는지 검증한다."""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from money_pipe.persistence.models import (
    ExecutionControlRow,
    PromotionSecurityStateRow,
)
from money_pipe.persistence.promotion_state import SqlAlchemyPromotionStateStore
from money_pipe.promotion.live_lock import LiveLock, LiveState

NOW = datetime(2026, 7, 29, 9, 30, tzinfo=UTC)
ACCOUNT = "sha256:" + "1" * 64
ATTESTATION = "sha256:" + "2" * 64


@pytest.fixture
def database() -> Iterator[tuple[Engine, sessionmaker[Session]]]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    ExecutionControlRow.__table__.create(engine)
    PromotionSecurityStateRow.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as session:
        session.add(
            ExecutionControlRow(
                execution_control_id="00000000-0000-0000-0000-000000000001",
                environment="TESTNET",
                hashed_account=ACCOUNT,
                execution_attestation_id=ATTESTATION,
                live_state="LOCKED",
                live_epoch=3,
                risk_policy_epoch=4,
                state="RUNNING",
                incident_epoch=0,
                reason="normal",
                version=0,
                updated_at=NOW,
            )
        )
    try:
        yield engine, sessions
    finally:
        engine.dispose()


def test_relock_atomically_updates_durable_state_and_execution_send_fence(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, sessions = database
    store = SqlAlchemyPromotionStateStore.initialize_locked(
        sessions,
        environment="TESTNET",
        hashed_account=ACCOUNT,
        execution_attestation_id=ATTESTATION,
        live_epoch=3,
        risk_policy_epoch=4,
        clock=lambda: NOW,
    )
    first = LiveLock.from_state_store(store)
    restarted = LiveLock.from_state_store(
        SqlAlchemyPromotionStateStore(
            sessions,
            environment="TESTNET",
            hashed_account=ACCOUNT,
            clock=lambda: NOW,
        )
    )

    epoch = first.relock("promotion_binding_changed")

    with sessions() as session:
        control = session.scalar(select(ExecutionControlRow))
        persisted = session.scalar(select(PromotionSecurityStateRow))

    assert epoch == 4
    assert restarted.live_epoch == 4
    assert restarted.state is LiveState.LOCKED
    assert control is not None
    assert control.live_epoch == 4
    assert control.live_state == "LOCKED"
    assert control.execution_attestation_id == ATTESTATION
    assert persisted is not None
    assert persisted.live_epoch == 4
    assert persisted.version >= 1
