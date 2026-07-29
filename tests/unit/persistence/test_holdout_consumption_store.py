"""최종 holdout 공개가 재시작 후에도 정확히 한 번인지 검증한다."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from money_pipe.persistence.holdout import SqlAlchemyHoldoutConsumptionStore
from money_pipe.persistence.models import HoldoutConsumptionRow
from money_pipe.research.manifest import ManifestError, TimeRange
from money_pipe.research.splits import HoldoutState

NOW = datetime(2026, 7, 29, 10, 0, tzinfo=UTC)


def _hash(marker: str) -> str:
    return "sha256:" + marker * 64


@pytest.fixture
def database() -> Iterator[tuple[Engine, sessionmaker[Session]]]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    HoldoutConsumptionRow.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        yield engine, sessions
    finally:
        engine.dispose()


def test_holdout_consumption_survives_store_recreation(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, sessions = database
    holdout = TimeRange(NOW - timedelta(days=365), NOW)
    first = SqlAlchemyHoldoutConsumptionStore(sessions, clock=lambda: NOW)

    receipt = first.consume_once(
        evaluation_id=_hash("1"),
        dataset_id=_hash("4"),
        holdout=holdout,
        candidate_hash=_hash("2"),
        risk_policy_hash=_hash("3"),
        completed_trades=40,
        minimum_trades=30,
    )

    recreated = SqlAlchemyHoldoutConsumptionStore(sessions, clock=lambda: NOW)
    with pytest.raises(ManifestError, match="holdout_already_revealed"):
        recreated.consume_once(
            evaluation_id=_hash("1"),
            dataset_id=_hash("4"),
            holdout=holdout,
            candidate_hash=_hash("2"),
            risk_policy_hash=_hash("3"),
            completed_trades=40,
            minimum_trades=30,
        )

    assert receipt.state is HoldoutState.REVEALED
    assert receipt.candidate_hash == _hash("2")
    assert receipt.dataset_id == _hash("4")
    assert receipt.receipt_hash.startswith("sha256:")


def test_exact_dataset_interval_cannot_be_reused_by_new_evaluation_or_policy(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, sessions = database
    holdout = TimeRange(NOW - timedelta(days=365), NOW)
    store = SqlAlchemyHoldoutConsumptionStore(sessions, clock=lambda: NOW)

    store.consume_once(
        evaluation_id=_hash("1"),
        dataset_id=_hash("4"),
        holdout=holdout,
        candidate_hash=_hash("2"),
        risk_policy_hash=_hash("3"),
        completed_trades=40,
        minimum_trades=30,
    )

    with pytest.raises(ManifestError, match="holdout_already_revealed"):
        store.consume_once(
            evaluation_id=_hash("5"),
            dataset_id=_hash("4"),
            holdout=holdout,
            candidate_hash=_hash("6"),
            risk_policy_hash=_hash("7"),
            completed_trades=41,
            minimum_trades=30,
        )
