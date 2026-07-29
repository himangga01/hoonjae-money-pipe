"""AUDIT_GAP이 실행 제어와 같은 영속 트랜잭션에 고정되는지 검증한다."""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from money_pipe.persistence.models import ExecutionControlRow, ExecutionIncidentRow
from money_pipe.persistence.resilience import (
    DatabaseBoundaryMonitor,
    DatabaseBoundaryObservation,
    DatabaseBoundaryState,
    SqlAlchemyAuditGapLatchStore,
)

NOW = datetime(2026, 7, 29, 9, 0, tzinfo=UTC)
ACCOUNT = "sha256:" + "1" * 64


@pytest.fixture
def database() -> Iterator[tuple[Engine, sessionmaker[Session]]]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    ExecutionControlRow.__table__.create(engine)
    ExecutionIncidentRow.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as session:
        session.add(
            ExecutionControlRow(
                execution_control_id="00000000-0000-0000-0000-000000000001",
                environment="TESTNET",
                hashed_account=ACCOUNT,
                execution_attestation_id="sha256:" + "2" * 64,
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


def _observation(*, anchor_matches: bool) -> DatabaseBoundaryObservation:
    return DatabaseBoundaryObservation(
        primary_available=True,
        write_probe_succeeded=True,
        storage_free_bytes=10_000,
        minimum_storage_free_bytes=1_000,
        replica_lag_seconds=0,
        maximum_replica_lag_seconds=5,
        restore_in_progress=False,
        worm_anchor_matches=anchor_matches,
        tombstone_catalog_matches=True,
    )


def test_audit_gap_atomically_latches_execution_control_and_survives_recreation(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, sessions = database
    first_store = SqlAlchemyAuditGapLatchStore(
        sessions,
        environment="TESTNET",
        hashed_account=ACCOUNT,
        clock=lambda: NOW,
    )
    first = DatabaseBoundaryMonitor(latch_store=first_store)

    gap = first.observe(_observation(anchor_matches=False))

    recreated = DatabaseBoundaryMonitor(
        latch_store=SqlAlchemyAuditGapLatchStore(
            sessions,
            environment="TESTNET",
            hashed_account=ACCOUNT,
            clock=lambda: NOW,
        )
    )
    later = recreated.observe(_observation(anchor_matches=True))
    with sessions() as session:
        control = session.scalar(select(ExecutionControlRow))
        incidents = tuple(session.scalars(select(ExecutionIncidentRow)))

    assert gap.state is DatabaseBoundaryState.AUDIT_GAP
    assert later.state is DatabaseBoundaryState.AUDIT_GAP
    assert control is not None
    assert control.state == "LATCHED_CRITICAL"
    assert control.live_state == "LOCKED"
    assert control.live_epoch == 4
    assert control.incident_epoch == 1
    assert control.reason == "audit_gap"
    assert len(incidents) == 1
    assert incidents[0].reason == "audit_gap"
    assert incidents[0].state == "OPEN"
