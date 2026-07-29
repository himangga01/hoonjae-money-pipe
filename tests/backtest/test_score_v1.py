"""Decimal 기반 SCORE_V1 공식과 undefined gate 테스트."""

from decimal import Decimal, ROUND_HALF_EVEN, getcontext

import pytest

from money_pipe.research.costs import CostScenarioName
from money_pipe.research.manifest import ManifestError
from money_pipe.research.metrics import (
    annualized_sharpe,
    cagr,
    max_drawdown,
    profit_factor,
)
from money_pipe.research.score import (
    HardGateMetrics,
    ScoreInputs,
    evaluate_hard_gates,
    round_score,
    score_v1,
)


def _inputs(**overrides: object) -> ScoreInputs:
    values: dict[str, object] = {
        "cagr": Decimal("0.50"),
        "max_drawdown": Decimal("0.10"),
        "calmar": Decimal("3"),
        "profit_factor": Decimal("2"),
        "positive_walk_forward_ratio": Decimal("0.8"),
        "largest_positive_segment_share": Decimal("0.25"),
        "base_net_return": Decimal("0.20"),
        "required_stress_returns": (
            (CostScenarioName.A, Decimal("0.18")),
            (CostScenarioName.B, Decimal("0.15")),
            (CostScenarioName.C, Decimal("0.10")),
            (CostScenarioName.D, Decimal("0.05")),
        ),
        "completed_trades": 50,
        "unfillable_order_ratio": Decimal("0.10"),
        "free_parameter_count": 2,
        "risk_policy_version": "MANUAL_V1",
    }
    values.update(overrides)
    return ScoreInputs(**values)


def test_score_v1_golden_components_use_exact_decimal_formula() -> None:
    result = score_v1(_inputs())

    assert result.components.profitability == Decimal("25.0")
    assert result.components.risk == Decimal("18.750")
    assert result.components.stability == Decimal("15.50")
    assert result.components.cost_resilience == Decimal("3.75")
    assert result.components.execution_realism == Decimal("7.00")
    assert result.components.simplicity == Decimal("4.0")
    assert result.total == Decimal("74.00")
    assert result.version == "SCORE_V1"


def test_only_final_score_is_rounded_half_even_to_two_places() -> None:
    original_precision = getcontext().prec

    assert round_score(Decimal("70.125")) == Decimal("70.12")
    assert round_score(Decimal("70.135")) == Decimal("70.14")
    assert getcontext().prec == original_precision
    assert ROUND_HALF_EVEN == "ROUND_HALF_EVEN"


def test_nonpositive_base_or_any_required_stress_return_scores_cost_as_zero() -> None:
    assert score_v1(_inputs(base_net_return=Decimal("0"))).components.cost_resilience == 0
    assert score_v1(
        _inputs(
            required_stress_returns=(
                (CostScenarioName.A, Decimal("0.1")),
                (CostScenarioName.B, Decimal("0")),
                (CostScenarioName.C, Decimal("0.1")),
                (CostScenarioName.D, Decimal("0.1")),
            )
        )
    ).components.cost_resilience == 0


def test_undefined_component_scores_zero_and_undefined_hard_gate_fails() -> None:
    result = score_v1(_inputs(cagr=None))
    decision = evaluate_hard_gates(
        HardGateMetrics(
            sharpe=None,
            profit_factor=Decimal("1.3"),
            max_drawdown=Decimal("0.1"),
            dsr_probability=Decimal("0.96"),
            pbo_probability=Decimal("0.1"),
            holdout_completed_trades=30,
            base_and_stress_returns=(
                (CostScenarioName.BASE, Decimal("0.1")),
                (CostScenarioName.A, Decimal("0.1")),
                (CostScenarioName.B, Decimal("0.1")),
                (CostScenarioName.C, Decimal("0.1")),
                (CostScenarioName.D, Decimal("0.1")),
            ),
            liquidation_count=0,
            adl_count=0,
        )
    )

    assert result.components.profitability == Decimal("12.5")
    assert result.undefined_components == ("cagr",)
    assert decision.passed is False
    assert "sharpe_undefined" in decision.failures


def test_cost_return_sets_require_named_base_a_b_c_d_scenarios() -> None:
    with pytest.raises(ManifestError, match="required_cost_scenarios_mismatch"):
        _inputs(
            required_stress_returns=(
                (CostScenarioName.A, Decimal("0.1")),
                (CostScenarioName.B, Decimal("0.1")),
                (CostScenarioName.C, Decimal("0.1")),
            )
        )

    with pytest.raises(ManifestError, match="required_cost_scenarios_mismatch"):
        evaluate_hard_gates(
            HardGateMetrics(
                sharpe=Decimal("1.1"),
                profit_factor=Decimal("1.3"),
                max_drawdown=Decimal("0.1"),
                dsr_probability=Decimal("0.96"),
                pbo_probability=Decimal("0.1"),
                holdout_completed_trades=30,
                base_and_stress_returns=(
                    (CostScenarioName.BASE, Decimal("0.1")),
                    (CostScenarioName.A, Decimal("0.1")),
                ),
                liquidation_count=0,
                adl_count=0,
            )
        )


def test_decimal_metrics_follow_manifest_definitions() -> None:
    returns = (Decimal("0.10"), Decimal("-0.05"), Decimal("0.02"))

    assert max_drawdown(returns) == Decimal("0.05")
    assert profit_factor((Decimal("10"), Decimal("-4"), Decimal("2"))) == Decimal("3")
    assert annualized_sharpe((Decimal("0.01"), Decimal("0.02"), Decimal("0.03"))) > 0
    assert cagr((Decimal("0.10"),), scored_calendar_days=Decimal("365.2425")) == Decimal(
        "0.10"
    )
