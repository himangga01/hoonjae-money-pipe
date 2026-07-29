"""TrialRegistry의 SQL append-only 저장과 재시작 복구 계약."""

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from money_pipe.persistence.models import TrialRegistrySnapshotRow
from money_pipe.persistence.trials import (
    SqlAlchemyTrialRegistryStore,
    TrialRegistryPersistenceError,
)
from money_pipe.research.trials import TrialDefinition, TrialRegistry

NOW = datetime(2026, 7, 29, 10, 0, tzinfo=UTC)
HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"


@pytest.fixture
def database() -> Iterator[tuple[Engine, sessionmaker[Session]]]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    TrialRegistrySnapshotRow.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        yield engine, sessions
    finally:
        engine.dispose()


def _registry() -> TrialRegistry:
    definitions = (
        TrialDefinition("trial-a", (("lookback", "10"),)),
        TrialDefinition("trial-b", (("lookback", "20"),)),
    )
    return TrialRegistry.preregister(
        family_id="trend",
        search_space=(("lookback", ("10", "20")),),
        selection_rule="lowest-id",
        expected_trials=definitions,
        code_hash=HASH_A,
        data_hash=HASH_B,
        registered_at=NOW,
    )


def _complete(registry: TrialRegistry, trial_id: str, attempt_id: str) -> None:
    registry.start_attempt(
        trial_id=trial_id,
        attempt_id=attempt_id,
        code_hash=HASH_A,
        data_hash=HASH_B,
    )
    registry.complete_attempt(
        attempt_id,
        daily_returns=(
            (NOW, Decimal("0.01")),
            (NOW.replace(day=30), Decimal("-0.005")),
        ),
    )


def test_append_only_registry_survives_repository_recreation(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, sessions = database
    registry = _registry()
    store = SqlAlchemyTrialRegistryStore(sessions, clock=lambda: NOW)
    first_hash = store.append(registry)

    _complete(registry, "trial-a", "attempt-a")
    _complete(registry, "trial-b", "attempt-b")
    final_hash = store.append(registry)

    restarted = SqlAlchemyTrialRegistryStore(sessions, clock=lambda: NOW)
    restored = restarted.load_latest(registry.registry_key)

    assert restored.sequence_hash == final_hash
    assert restored.events == registry.events
    assert restored.build_return_matrix().matrix_hash == registry.build_return_matrix().matrix_hash
    assert first_hash != final_hash
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(TrialRegistrySnapshotRow)) == 2


def test_same_registry_sequence_number_rejects_a_divergent_history(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, sessions = database
    canonical = _registry()
    divergent = _registry()
    _complete(canonical, "trial-a", "attempt-a")
    _complete(divergent, "trial-a", "attempt-divergent")
    store = SqlAlchemyTrialRegistryStore(sessions, clock=lambda: NOW)
    store.append(canonical)

    with pytest.raises(
        TrialRegistryPersistenceError,
        match="trial_registry_history_conflict",
    ):
        store.append(divergent)
