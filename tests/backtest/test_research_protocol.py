"""RESEARCH_PROTOCOL_V1 walk-forward와 one-time holdout 테스트."""

from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.research.manifest import ManifestError, TimeRange
from money_pipe.research.splits import (
    HoldoutGuard,
    HoldoutState,
    OfflineInMemoryHoldoutConsumptionStore,
    ResearchProtocol,
    build_research_plan,
)

HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"


def _at(year: int, month: int = 1, day: int = 1) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


def test_protocol_builds_at_least_eight_expanding_730_90_90_folds() -> None:
    plan = build_research_plan(
        dataset_range=TimeRange(_at(2018), _at(2026)),
        lookback_days=30,
        max_holding_days=10,
    )

    assert plan.protocol == ResearchProtocol()
    assert len(plan.folds) >= 8
    assert plan.holdout.end - plan.holdout.start == timedelta(days=365)
    assert all(fold.oos.end - fold.oos.start == timedelta(days=90) for fold in plan.folds)
    assert all(
        fold.train.end - fold.train.start >= timedelta(days=730)
        for fold in plan.folds
    )
    assert all(
        later.oos.start - earlier.oos.start == timedelta(days=90)
        for earlier, later in zip(plan.folds, plan.folds[1:], strict=False)
    )
    assert all(
        later.train.start == earlier.train.start
        and later.train.end > earlier.train.end
        for earlier, later in zip(plan.folds, plan.folds[1:], strict=False)
    )


def test_selection_freezes_before_oos_with_purge_and_embargo_boundaries() -> None:
    plan = build_research_plan(
        dataset_range=TimeRange(_at(2018), _at(2026)),
        lookback_days=30,
        max_holding_days=45,
    )

    first = plan.folds[0]
    assert first.purge_days == 45
    assert first.embargo_days == 45
    assert first.selection_frozen_at == first.train.end
    assert first.oos.start - first.train.end == timedelta(days=45)
    assert first.embargo_until == first.oos.end + timedelta(days=45)


def test_protocol_rejects_history_that_cannot_supply_eight_folds() -> None:
    with pytest.raises(ManifestError, match="insufficient_walk_forward_folds"):
        build_research_plan(
            dataset_range=TimeRange(_at(2021), _at(2026)),
            lookback_days=365,
            max_holding_days=1,
        )


def test_holdout_is_revealed_once_and_cannot_be_reused() -> None:
    guard = HoldoutGuard(
        holdout=TimeRange(_at(2025), _at(2026)),
        frozen_candidate_hash=HASH_A,
    )

    receipt = guard.reveal(candidate_hash=HASH_A, completed_trades=30)

    assert receipt.state is HoldoutState.REVEALED
    assert receipt.completed_trades == 30
    with pytest.raises(ManifestError, match="holdout_already_revealed"):
        guard.reveal(candidate_hash=HASH_A, completed_trades=30)


def test_post_reveal_candidate_change_consumes_holdout_and_trade_shortfall_fails() -> None:
    guard = HoldoutGuard(
        holdout=TimeRange(_at(2025), _at(2026)),
        frozen_candidate_hash=HASH_A,
    )
    with pytest.raises(ManifestError, match="holdout_trade_minimum_not_met"):
        guard.reveal(candidate_hash=HASH_A, completed_trades=29)

    guard.reveal(candidate_hash=HASH_A, completed_trades=30)
    with pytest.raises(ManifestError, match="holdout_consumed_by_candidate_change"):
        guard.assert_candidate_unchanged(HASH_B)
    assert guard.state is HoldoutState.CONSUMED


def test_offline_store_rejects_same_dataset_interval_under_new_evaluation() -> None:
    store = OfflineInMemoryHoldoutConsumptionStore()
    holdout = TimeRange(_at(2025), _at(2026))
    store.consume_once(
        evaluation_id=HASH_A,
        dataset_id=HASH_B,
        holdout=holdout,
        candidate_hash=HASH_A,
        risk_policy_hash=HASH_B,
        completed_trades=30,
        minimum_trades=30,
    )

    with pytest.raises(ManifestError, match="holdout_already_revealed"):
        store.consume_once(
            evaluation_id=f"sha256:{'c' * 64}",
            dataset_id=HASH_B,
            holdout=holdout,
            candidate_hash=f"sha256:{'d' * 64}",
            risk_policy_hash=f"sha256:{'e' * 64}",
            completed_trades=30,
            minimum_trades=30,
        )
