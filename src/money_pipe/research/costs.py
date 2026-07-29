"""Versioned COST_STRESS_V1 vectors with single-application semantics."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from money_pipe.domain.values import canonical_decimal_text
from money_pipe.research.manifest import ManifestError

_ZERO = Decimal(0)
_ONE = Decimal(1)


class CostScenarioName(StrEnum):
    """Closed scenario names in the normative base/A/B/C/D order."""

    BASE = "BASE"
    A = "A"
    B = "B"
    C = "C"
    D = "D"


REQUIRED_STRESS_SCENARIOS = (
    CostScenarioName.A,
    CostScenarioName.B,
    CostScenarioName.C,
    CostScenarioName.D,
)
REQUIRED_ALL_SCENARIOS = (CostScenarioName.BASE, *REQUIRED_STRESS_SCENARIOS)


@dataclass(frozen=True, slots=True)
class CostScenario:
    """One multiplier/delay vector relative to the unstressed base exactly once."""

    name: CostScenarioName
    fee_multiplier: Decimal
    slippage_multiplier: Decimal
    funding_debit_multiplier: Decimal
    funding_credit_multiplier: Decimal
    signal_delay_bars: int
    new_order_delay_bars: int
    cancel_delay_bars: int
    fill_depth_cap_multiplier: Decimal
    stop_gap_multiplier: Decimal
    version: str = "COST_STRESS_V1"

    def __post_init__(self) -> None:
        if not isinstance(self.name, CostScenarioName) or self.version != "COST_STRESS_V1":
            raise ManifestError("cost_stress_v1_scenario_required")
        for value in (
            self.fee_multiplier,
            self.slippage_multiplier,
            self.funding_debit_multiplier,
            self.funding_credit_multiplier,
            self.fill_depth_cap_multiplier,
            self.stop_gap_multiplier,
        ):
            _nonnegative_decimal(value)
        if self.fill_depth_cap_multiplier > 1:
            raise ManifestError("fill_depth_cap_multiplier_out_of_range")
        for value in (
            self.signal_delay_bars,
            self.new_order_delay_bars,
            self.cancel_delay_bars,
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ManifestError("nonnegative_bar_delay_required")

    def payload(self) -> dict[str, object]:
        """Return the complete canonical COST_STRESS_V1 vector."""
        return {
            "cancel_delay_bars": self.cancel_delay_bars,
            "fee_multiplier": _decimal_text(self.fee_multiplier),
            "fill_depth_cap_multiplier": _decimal_text(
                self.fill_depth_cap_multiplier
            ),
            "funding_credit_multiplier": _decimal_text(
                self.funding_credit_multiplier
            ),
            "funding_debit_multiplier": _decimal_text(
                self.funding_debit_multiplier
            ),
            "name": self.name.value,
            "new_order_delay_bars": self.new_order_delay_bars,
            "signal_delay_bars": self.signal_delay_bars,
            "slippage_multiplier": _decimal_text(self.slippage_multiplier),
            "stop_gap_multiplier": _decimal_text(self.stop_gap_multiplier),
            "version": self.version,
        }


@dataclass(frozen=True, slots=True)
class BaseCostModel:
    """Point-in-time base fee, slippage, and directional funding rates."""

    fee_rate: Decimal
    slippage_rate: Decimal
    funding_debit_rate: Decimal
    funding_credit_rate: Decimal

    def __post_init__(self) -> None:
        for value in (
            self.fee_rate,
            self.slippage_rate,
            self.funding_debit_rate,
            self.funding_credit_rate,
        ):
            _nonnegative_decimal(value)

    def payload(self) -> dict[str, str]:
        """Return every point-in-time base rate in canonical form."""
        return {
            "fee_rate": _decimal_text(self.fee_rate),
            "funding_credit_rate": _decimal_text(self.funding_credit_rate),
            "funding_debit_rate": _decimal_text(self.funding_debit_rate),
            "slippage_rate": _decimal_text(self.slippage_rate),
        }

    @classmethod
    def zero(cls) -> "BaseCostModel":
        return cls(_ZERO, _ZERO, _ZERO, _ZERO)


def cost_stress_v1() -> tuple[CostScenario, ...]:
    """Return the frozen base/A/B/C/D vectors in deterministic order."""
    return (
        CostScenario(
            CostScenarioName.BASE,
            _ONE,
            _ONE,
            _ONE,
            _ONE,
            0,
            0,
            0,
            _ONE,
            _ONE,
        ),
        CostScenario(
            CostScenarioName.A,
            Decimal("1.5"),
            Decimal("1.5"),
            _ONE,
            _ONE,
            0,
            0,
            0,
            _ONE,
            _ONE,
        ),
        CostScenario(
            CostScenarioName.B,
            _ONE,
            _ONE,
            Decimal("1.5"),
            _ZERO,
            0,
            0,
            0,
            _ONE,
            _ONE,
        ),
        CostScenario(
            CostScenarioName.C,
            _ONE,
            _ONE,
            _ONE,
            _ONE,
            1,
            1,
            2,
            Decimal("0.5"),
            _ONE,
        ),
        CostScenario(
            CostScenarioName.D,
            Decimal("1.5"),
            Decimal("1.5"),
            Decimal("1.5"),
            _ZERO,
            1,
            1,
            2,
            Decimal("0.5"),
            Decimal("1.5"),
        ),
    )


def apply_cost_scenario(
    base: BaseCostModel,
    scenario: CostScenario,
) -> BaseCostModel:
    """Apply each scenario multiplier to point-in-time base exactly once."""
    if not isinstance(base, BaseCostModel):
        raise ManifestError("base_cost_model_required")
    require_frozen_cost_scenario(scenario)
    return BaseCostModel(
        fee_rate=base.fee_rate * scenario.fee_multiplier,
        slippage_rate=base.slippage_rate * scenario.slippage_multiplier,
        funding_debit_rate=base.funding_debit_rate * scenario.funding_debit_multiplier,
        funding_credit_rate=base.funding_credit_rate * scenario.funding_credit_multiplier,
    )


def scenario_by_name(name: CostScenarioName) -> CostScenario:
    """Resolve only a frozen COST_STRESS_V1 vector."""
    for scenario in cost_stress_v1():
        if scenario.name is name:
            return scenario
    raise ManifestError("cost_stress_v1_scenario_required")


def require_frozen_cost_scenario(scenario: CostScenario) -> None:
    """Reject a validly shaped vector whose values do not match its frozen name."""
    if not isinstance(scenario, CostScenario):
        raise ManifestError("cost_scenario_required")
    if scenario != scenario_by_name(scenario.name):
        raise ManifestError("cost_stress_v1_vector_mismatch")


def _nonnegative_decimal(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ManifestError("nonnegative_finite_decimal_required")


def _decimal_text(value: Decimal) -> str:
    return canonical_decimal_text(value)
