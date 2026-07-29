"""Exact Decimal SCORE_V1 components and fail-closed hard gates."""

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from money_pipe.research.costs import (
    REQUIRED_ALL_SCENARIOS,
    REQUIRED_STRESS_SCENARIOS,
    CostScenarioName,
)
from money_pipe.research.manifest import ManifestError

_ZERO = Decimal(0)
_ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class ScoreInputs:
    """Frozen SCORE_V1 inputs including RiskPolicy identity."""

    cagr: Decimal | None
    max_drawdown: Decimal | None
    calmar: Decimal | None
    profit_factor: Decimal | None
    positive_walk_forward_ratio: Decimal | None
    largest_positive_segment_share: Decimal | None
    base_net_return: Decimal | None
    required_stress_returns: tuple[tuple[CostScenarioName, Decimal], ...]
    completed_trades: int
    unfillable_order_ratio: Decimal | None
    free_parameter_count: int
    risk_policy_version: str

    def __post_init__(self) -> None:
        for value in (
            self.cagr,
            self.max_drawdown,
            self.calmar,
            self.profit_factor,
            self.positive_walk_forward_ratio,
            self.largest_positive_segment_share,
            self.base_net_return,
            self.unfillable_order_ratio,
        ):
            if value is not None and (
                not isinstance(value, Decimal) or value.is_nan()
            ):
                raise ManifestError("decimal_score_input_required")
        _validate_cost_returns(
            self.required_stress_returns,
            REQUIRED_STRESS_SCENARIOS,
        )
        for value in (self.completed_trades, self.free_parameter_count):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ManifestError("nonnegative_score_count_required")
        if not isinstance(self.risk_policy_version, str) or not self.risk_policy_version:
            raise ManifestError("risk_policy_version_required")


@dataclass(frozen=True, slots=True)
class ScoreComponents:
    """Unrounded SCORE_V1 component totals."""

    profitability: Decimal
    risk: Decimal
    stability: Decimal
    cost_resilience: Decimal
    execution_realism: Decimal
    simplicity: Decimal

    @property
    def total(self) -> Decimal:
        return (
            self.profitability
            + self.risk
            + self.stability
            + self.cost_resilience
            + self.execution_realism
            + self.simplicity
        )


@dataclass(frozen=True, slots=True)
class ScoreResult:
    """One frozen score and explicit undefined-component evidence."""

    version: str
    total: Decimal
    components: ScoreComponents
    undefined_components: tuple[str, ...]
    risk_policy_version: str


@dataclass(frozen=True, slots=True)
class HardGateMetrics:
    """Standalone final-holdout and multiple-testing hard-gate inputs."""

    sharpe: Decimal | None
    profit_factor: Decimal | None
    max_drawdown: Decimal | None
    dsr_probability: Decimal | None
    pbo_probability: Decimal | None
    holdout_completed_trades: int
    base_and_stress_returns: tuple[tuple[CostScenarioName, Decimal], ...]
    liquidation_count: int
    adl_count: int

    def __post_init__(self) -> None:
        _validate_cost_returns(
            self.base_and_stress_returns,
            REQUIRED_ALL_SCENARIOS,
        )


@dataclass(frozen=True, slots=True)
class HardGateDecision:
    """Fail-closed hard-gate decision with stable reason codes."""

    passed: bool
    failures: tuple[str, ...]


def score_v1(inputs: ScoreInputs) -> ScoreResult:
    """Apply 25/25/20/15/10/5 weights and round only the final sum."""
    if not isinstance(inputs, ScoreInputs):
        raise ManifestError("score_inputs_required")
    undefined: list[str] = []
    with localcontext() as context:
        context.prec = max(context.prec, 50)
        profitability = (
            Decimal("12.5")
            * _ratio_component(inputs.cagr, Decimal("0.50"), "cagr", undefined)
            + Decimal("12.5")
            * _profit_factor_component(inputs.profit_factor, undefined)
        )
        risk = (
            Decimal("12.5")
            * _drawdown_component(inputs.max_drawdown, undefined)
            + Decimal("12.5")
            * _ratio_component(inputs.calmar, Decimal("3"), "calmar", undefined)
        )
        stability = (
            Decimal("10")
            * _direct_component(
                inputs.positive_walk_forward_ratio,
                "positive_walk_forward_ratio",
                undefined,
            )
            + Decimal("10")
            * _inverse_component(
                inputs.largest_positive_segment_share,
                "largest_positive_segment_share",
                undefined,
            )
        )
        cost_resilience = Decimal("15") * _cost_component(inputs, undefined)
        execution_realism = (
            Decimal("5") * _clamp01(Decimal(inputs.completed_trades) / Decimal(100))
            + Decimal("5")
            * _inverse_component(
                inputs.unfillable_order_ratio,
                "unfillable_order_ratio",
                undefined,
            )
        )
        simplicity = Decimal("5") * _clamp01(
            _ONE - Decimal(inputs.free_parameter_count) / Decimal(10)
        )
        components = ScoreComponents(
            profitability=profitability,
            risk=risk,
            stability=stability,
            cost_resilience=cost_resilience,
            execution_realism=execution_realism,
            simplicity=simplicity,
        )
        return ScoreResult(
            version="SCORE_V1",
            total=round_score(components.total),
            components=components,
            undefined_components=tuple(dict.fromkeys(undefined)),
            risk_policy_version=inputs.risk_policy_version,
        )


def round_score(value: Decimal) -> Decimal:
    """Use Decimal ROUND_HALF_EVEN only at the final score boundary."""
    _finite(value)
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


def evaluate_hard_gates(metrics: HardGateMetrics) -> HardGateDecision:
    """Apply VR-004..VR-006 thresholds independently of aggregate OOS score."""
    if not isinstance(metrics, HardGateMetrics):
        raise ManifestError("hard_gate_metrics_required")
    failures: list[str] = []
    _minimum(metrics.sharpe, Decimal("1.00"), "sharpe", failures)
    _minimum(metrics.profit_factor, Decimal("1.20"), "profit_factor", failures)
    _maximum(metrics.max_drawdown, Decimal("0.20"), "max_drawdown", failures)
    _minimum(metrics.dsr_probability, Decimal("0.95"), "dsr_probability", failures)
    _maximum(metrics.pbo_probability, Decimal("0.20"), "pbo_probability", failures)
    if (
        isinstance(metrics.holdout_completed_trades, bool)
        or not isinstance(metrics.holdout_completed_trades, int)
        or metrics.holdout_completed_trades < 30
    ):
        failures.append("holdout_completed_trades_below_minimum")
    for _, value in metrics.base_and_stress_returns:
        if value <= 0:
            failures.append("base_or_stress_return_nonpositive")
            break
    for count, name in (
        (metrics.liquidation_count, "liquidation_count"),
        (metrics.adl_count, "adl_count"),
    ):
        if isinstance(count, bool) or not isinstance(count, int) or count != 0:
            failures.append(f"{name}_nonzero")
    return HardGateDecision(passed=not failures, failures=tuple(failures))


def _ratio_component(
    value: Decimal | None,
    denominator: Decimal,
    name: str,
    undefined: list[str],
) -> Decimal:
    if value is None or not value.is_finite():
        undefined.append(name)
        return _ZERO
    return _clamp01(value / denominator)


def _profit_factor_component(
    value: Decimal | None,
    undefined: list[str],
) -> Decimal:
    if value is None or value.is_nan():
        undefined.append("profit_factor")
        return _ZERO
    score_input = Decimal("2") if value == Decimal("Infinity") else value
    return _clamp01(score_input - _ONE)


def _drawdown_component(
    value: Decimal | None,
    undefined: list[str],
) -> Decimal:
    if value is None or not value.is_finite():
        undefined.append("max_drawdown")
        return _ZERO
    return _clamp01(_ONE - value / Decimal("0.20"))


def _direct_component(
    value: Decimal | None,
    name: str,
    undefined: list[str],
) -> Decimal:
    if value is None or not value.is_finite():
        undefined.append(name)
        return _ZERO
    return _clamp01(value)


def _inverse_component(
    value: Decimal | None,
    name: str,
    undefined: list[str],
) -> Decimal:
    if value is None or not value.is_finite():
        undefined.append(name)
        return _ZERO
    return _clamp01(_ONE - value)


def _cost_component(inputs: ScoreInputs, undefined: list[str]) -> Decimal:
    base = inputs.base_net_return
    if base is None or not base.is_finite():
        undefined.append("base_net_return")
        return _ZERO
    stress_values = tuple(value for _, value in inputs.required_stress_returns)
    if base <= 0 or any(value <= 0 for value in stress_values):
        return _ZERO
    return _clamp01(min(stress_values) / base)


def _minimum(
    value: Decimal | None,
    threshold: Decimal,
    name: str,
    failures: list[str],
) -> None:
    if value is None or not isinstance(value, Decimal) or not value.is_finite():
        failures.append(f"{name}_undefined")
    elif value < threshold:
        failures.append(f"{name}_below_minimum")


def _maximum(
    value: Decimal | None,
    threshold: Decimal,
    name: str,
    failures: list[str],
) -> None:
    if value is None or not isinstance(value, Decimal) or not value.is_finite():
        failures.append(f"{name}_undefined")
    elif value > threshold:
        failures.append(f"{name}_above_maximum")


def _clamp01(value: Decimal) -> Decimal:
    return min(_ONE, max(_ZERO, value))


def _finite(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ManifestError("finite_decimal_required")


def _validate_cost_returns(
    values: object,
    expected_names: tuple[CostScenarioName, ...],
) -> None:
    if not isinstance(values, tuple) or len(values) != len(expected_names):
        raise ManifestError("required_cost_scenarios_mismatch")
    names: list[CostScenarioName] = []
    for item in values:
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or not isinstance(item[0], CostScenarioName)
        ):
            raise ManifestError("required_cost_scenarios_mismatch")
        names.append(item[0])
        _finite(item[1])
    if tuple(names) != expected_names:
        raise ManifestError("required_cost_scenarios_mismatch")
