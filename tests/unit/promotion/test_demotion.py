"""SR-005 즉시 중지와 ROLLING_SCORE_V1 자동 강등을 검증한다."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.promotion.demotion import (
    DemotionAction,
    DemotionEvaluator,
    PromotionIncident,
    RollingPerformanceEvidence,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 29, 0, 5, tzinfo=UTC)


def _evidence() -> RollingPerformanceEvidence:
    return RollingPerformanceEvidence(
        live_started_at=NOW - timedelta(days=91),
        evaluated_at=NOW,
        observation_days=30,
        completed_trades=30,
        net_return=Decimal("0.01"),
        profit_factor=Decimal("1.10"),
        rolling_score=Decimal("70"),
        score_formula_version="ROLLING_SCORE_V1",
    )


@pytest.mark.parametrize("incident", list(PromotionIncident))
def test_every_sr005_incident_halts_immediately(incident: PromotionIncident) -> None:
    decision = DemotionEvaluator().evaluate(_evidence(), incidents=frozenset({incident}))

    assert decision.action is DemotionAction.HALT
    assert decision.reason == f"sr005:{incident.value}"


def test_rolling_score_below_70_demotes_to_testnet() -> None:
    decision = DemotionEvaluator().evaluate(
        replace(_evidence(), rolling_score=Decimal("69.99"))
    )

    assert decision.action is DemotionAction.DEMOTE
    assert decision.reason == "rolling_score_below_70"


def test_nonpositive_return_and_profit_factor_below_one_demotes() -> None:
    decision = DemotionEvaluator().evaluate(
        replace(
            _evidence(),
            net_return=Decimal("0"),
            profit_factor=Decimal("0.99"),
        )
    )

    assert decision.action is DemotionAction.DEMOTE
    assert decision.reason == "rolling_performance_failed"


def test_fewer_than_30_trades_after_90_days_demotes_for_insufficient_evidence() -> None:
    decision = DemotionEvaluator().evaluate(
        replace(_evidence(), completed_trades=29)
    )

    assert decision.action is DemotionAction.DEMOTE
    assert decision.reason == "insufficient_90_day_evidence"


def test_incomplete_rolling_window_does_not_prematurely_demote_before_90_days() -> None:
    decision = DemotionEvaluator().evaluate(
        replace(
            _evidence(),
            live_started_at=NOW - timedelta(days=89),
            observation_days=29,
            completed_trades=29,
            rolling_score=Decimal("70"),
        )
    )

    assert decision.action is DemotionAction.KEEP


def test_available_evidence_with_score_below_70_demotes_before_30_trades() -> None:
    decision = DemotionEvaluator().evaluate(
        replace(
            _evidence(),
            live_started_at=NOW - timedelta(days=10),
            observation_days=10,
            completed_trades=5,
            rolling_score=Decimal("69.99"),
        )
    )

    assert decision.action is DemotionAction.DEMOTE
    assert decision.reason == "rolling_score_below_70"
