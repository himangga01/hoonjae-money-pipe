"""VR-013 append-only trial registry와 matrix hash 테스트."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.research.manifest import ManifestError
from money_pipe.research.trials import (
    TrialDefinition,
    TrialRegistry,
    TrialStatus,
)

HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"


def _definitions() -> tuple[TrialDefinition, ...]:
    return tuple(
        TrialDefinition(
            trial_id=f"trial-{index:02d}",
            parameters=(("lookback", str(10 + index)),),
        )
        for index in range(10)
    )


def _registry() -> TrialRegistry:
    return TrialRegistry.preregister(
        family_id="trend-v1",
        search_space=(("lookback", ("10", "11", "12", "13", "14", "15", "16", "17", "18", "19")),),
        selection_rule="highest-oos-score",
        expected_trials=_definitions(),
        code_hash=HASH_A,
        data_hash=HASH_B,
        registered_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


def _returns(value: str) -> tuple[tuple[datetime, Decimal], ...]:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    return tuple((start + timedelta(days=index), Decimal(value)) for index in range(200))


def test_unregistered_trial_cannot_start_after_results_are_possible() -> None:
    registry = _registry()
    with pytest.raises(ManifestError, match="trial_not_preregistered"):
        registry.start_attempt(
            trial_id="trial-unknown",
            attempt_id="attempt-1",
            code_hash=HASH_A,
            data_hash=HASH_B,
        )


def test_viewed_failed_attempt_blocks_until_same_attempt_completes() -> None:
    registry = _registry()
    registry.start_attempt(
        trial_id="trial-00",
        attempt_id="attempt-1",
        code_hash=HASH_A,
        data_hash=HASH_B,
    )
    registry.mark_result_viewed("attempt-1")
    registry.fail_attempt("attempt-1", reason="worker_lost")

    assert registry.promotion_blockers() == ("viewed_attempt_incomplete:attempt-1",)
    registry.complete_attempt("attempt-1", daily_returns=_returns("0.001"))
    assert registry.promotion_blockers() == ()


def test_completed_no_trade_trial_becomes_an_all_zero_matrix_column() -> None:
    registry = _registry()
    for index, definition in enumerate(_definitions()):
        attempt_id = f"attempt-{index:02d}"
        registry.start_attempt(
            trial_id=definition.trial_id,
            attempt_id=attempt_id,
            code_hash=HASH_A,
            data_hash=HASH_B,
        )
        registry.complete_attempt(
            attempt_id,
            daily_returns=() if index == 0 else _returns("0.001"),
            no_trade=index == 0,
            no_trade_dates=tuple(date for date, _ in _returns("0")),
        )

    matrix = registry.build_return_matrix()

    assert matrix.trial_ids == tuple(definition.trial_id for definition in _definitions())
    assert all(row[0] == 0 for row in matrix.rows)
    assert matrix.matrix_hash.startswith("sha256:")


def test_registry_sequence_hash_is_deterministic_and_append_only() -> None:
    first = _registry()
    second = _registry()
    initial_hash = first.sequence_hash

    for registry in (first, second):
        registry.start_attempt(
            trial_id="trial-00",
            attempt_id="attempt-00",
            code_hash=HASH_A,
            data_hash=HASH_B,
        )
        registry.complete_attempt("attempt-00", daily_returns=_returns("0.001"))

    assert first.sequence_hash != initial_hash
    assert first.sequence_hash == second.sequence_hash
    assert first.events[0].status is TrialStatus.REGISTERED


def test_preexecution_rejection_retains_reason_but_is_excluded_from_matrix() -> None:
    registry = _registry()

    registry.reject_before_execution("trial-00", reason="constraint:max_leverage")

    assert registry.events[-1].status is TrialStatus.REJECTED_CONSTRAINT
    assert registry.events[-1].reason == "constraint:max_leverage"
    with pytest.raises(ManifestError, match="incomplete_trial_registry"):
        registry.build_return_matrix()
