"""Immutable MANUAL_V1 hard-limit policy."""

from dataclasses import dataclass
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DecimalException,
    Inexact,
    InvalidOperation,
    Rounded,
    localcontext,
)
from enum import StrEnum

from money_pipe.domain.enums import MarketType, PositionDirection

_CALCULATION_PRECISION = 80
_CALCULATION_MAX_EXPONENT = 100_000
_MAX_INPUT_ADJUSTED_EXPONENT = 10_000
# Two caller-controlled coefficients meet in the liquidation-buffer product.
# Keeping each at 32 significant digits leaves deterministic guard digits at precision 80.
_MAX_INPUT_SIGNIFICANT_DIGITS = 32
_EXACT_ARITHMETIC_PRECISION = (
    2 * _MAX_INPUT_ADJUSTED_EXPONENT + 2 * _MAX_INPUT_SIGNIFICANT_DIGITS + 8
)
_POLICY_DECIMAL_CONTEXT = Context(
    prec=_CALCULATION_PRECISION,
    rounding=ROUND_HALF_EVEN,
    Emin=-_CALCULATION_MAX_EXPONENT,
    Emax=_CALCULATION_MAX_EXPONENT,
)
_EXACT_DECIMAL_CONTEXT = Context(
    prec=_EXACT_ARITHMETIC_PRECISION,
    rounding=ROUND_HALF_EVEN,
    Emin=-_CALCULATION_MAX_EXPONENT,
    Emax=_CALCULATION_MAX_EXPONENT,
)
_EXACT_DECIMAL_CONTEXT.traps[Inexact] = True
_EXACT_DECIMAL_CONTEXT.traps[Rounded] = True


class RiskCode(StrEnum):
    """Closed MANUAL_V1 rejection reasons."""

    INVALID_REQUEST = "INVALID_REQUEST"
    PLANNED_LOSS_LIMIT = "PLANNED_LOSS_LIMIT"
    AGGREGATE_RISK_LIMIT = "AGGREGATE_RISK_LIMIT"
    SPOT_BUDGET_LIMIT = "SPOT_BUDGET_LIMIT"
    FUTURES_MARGIN_LIMIT = "FUTURES_MARGIN_LIMIT"
    FUTURES_NOTIONAL_LIMIT = "FUTURES_NOTIONAL_LIMIT"
    LEVERAGE_LIMIT = "LEVERAGE_LIMIT"
    CONCURRENT_INTENT_LIMIT = "CONCURRENT_INTENT_LIMIT"
    AUTHORITY_MISMATCH = "AUTHORITY_MISMATCH"
    MARK_PRICE_TRIGGER_REQUIRED = "MARK_PRICE_TRIGGER_REQUIRED"
    LIQUIDATION_DIRECTION = "LIQUIDATION_DIRECTION"
    LIQUIDATION_BUFFER = "LIQUIDATION_BUFFER"
    DAILY_LOSS_LIMIT = "DAILY_LOSS_LIMIT"
    DRAWDOWN_LIMIT = "DRAWDOWN_LIMIT"


@dataclass(frozen=True, slots=True)
class RiskRequest:
    """Worst-case exposure requested by one preview."""

    symbol: str
    base_asset: str
    market: MarketType
    direction: PositionDirection
    equity: Decimal
    planned_loss: Decimal
    spot_budget: Decimal
    futures_margin: Decimal
    futures_notional: Decimal
    leverage: Decimal
    gap_stressed_loss: Decimal
    stop_price: Decimal
    liquidation_price: Decimal | None
    mark_price: Decimal | None
    liquidation_buffer: Decimal
    trigger_basis: str | None


@dataclass(frozen=True, slots=True)
class RiskSnapshot:
    """Authoritative account-wide utilization before this request."""

    aggregate_open_risk: Decimal
    spot_budget: Decimal
    futures_margin: Decimal
    futures_notional: Decimal
    manual_intents: int
    external_or_orphaned: bool
    daily_loss: Decimal = Decimal(0)
    drawdown: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """Decision plus exact utilization and remaining amounts."""

    allowed: bool
    codes: tuple[RiskCode, ...]
    utilization: dict[str, Decimal]
    remaining: dict[str, Decimal]


class ManualRiskPolicy:
    """MANUAL_V1 fixed limits; confirmations cannot alter these values."""

    planned_loss_ratio = Decimal("0.005")
    aggregate_risk_ratio = Decimal("0.02")
    spot_budget_ratio = Decimal("0.10")
    futures_margin_ratio = Decimal("0.05")
    futures_notional_ratio = Decimal("0.20")
    max_leverage = Decimal(5)
    max_manual_intents = 3
    daily_loss_ratio = Decimal("0.02")
    drawdown_ratio = Decimal("0.05")

    def evaluate(self, request: RiskRequest, snapshot: RiskSnapshot) -> RiskDecision:
        """Evaluate current plus requested exposure without clamping any value."""
        try:
            with localcontext(_POLICY_DECIMAL_CONTEXT):
                if not _valid_request_and_snapshot(request, snapshot):
                    return RiskDecision(False, (RiskCode.INVALID_REQUEST,), {}, {})
                return self._evaluate_valid(request, snapshot)
        except DecimalException:
            return RiskDecision(False, (RiskCode.INVALID_REQUEST,), {}, {})

    def _evaluate_valid(
        self,
        request: RiskRequest,
        snapshot: RiskSnapshot,
    ) -> RiskDecision:
        """Evaluate already-validated inputs inside the fixed policy context."""
        codes: list[RiskCode] = []

        worst_loss = max(request.planned_loss, request.gap_stressed_loss)
        limits = {
            "planned_loss": request.equity * self.planned_loss_ratio,
            "aggregate_open_risk": request.equity * self.aggregate_risk_ratio,
            "spot_budget": request.equity * self.spot_budget_ratio,
            "futures_margin": request.equity * self.futures_margin_ratio,
            "futures_notional": request.equity * self.futures_notional_ratio,
        }
        used_terms: dict[str, tuple[Decimal, ...]] = {
            "planned_loss": (worst_loss,),
            "aggregate_open_risk": (snapshot.aggregate_open_risk, worst_loss),
            "spot_budget": (snapshot.spot_budget, request.spot_budget),
            "futures_margin": (snapshot.futures_margin, request.futures_margin),
            "futures_notional": (snapshot.futures_notional, request.futures_notional),
        }
        checks = (
            ("planned_loss", RiskCode.PLANNED_LOSS_LIMIT),
            ("aggregate_open_risk", RiskCode.AGGREGATE_RISK_LIMIT),
            ("spot_budget", RiskCode.SPOT_BUDGET_LIMIT),
            ("futures_margin", RiskCode.FUTURES_MARGIN_LIMIT),
            ("futures_notional", RiskCode.FUTURES_NOTIONAL_LIMIT),
        )
        for field, code in checks:
            if _exact_sum_exceeds_limit(used_terms[field], limits[field]):
                codes.append(code)
        if request.leverage > self.max_leverage:
            codes.append(RiskCode.LEVERAGE_LIMIT)
        if snapshot.manual_intents + 1 > self.max_manual_intents:
            codes.append(RiskCode.CONCURRENT_INTENT_LIMIT)
        if snapshot.external_or_orphaned:
            codes.append(RiskCode.AUTHORITY_MISMATCH)
        if snapshot.daily_loss >= self.daily_loss_ratio:
            codes.append(RiskCode.DAILY_LOSS_LIMIT)
        if snapshot.drawdown >= self.drawdown_ratio:
            codes.append(RiskCode.DRAWDOWN_LIMIT)
        if request.market is MarketType.PERPETUAL:
            if request.trigger_basis != "MARK_PRICE":
                codes.append(RiskCode.MARK_PRICE_TRIGGER_REQUIRED)
            if not _liquidation_direction_valid(request):
                codes.append(RiskCode.LIQUIDATION_DIRECTION)
            if not _stop_precedes_liquidation(request):
                codes.append(RiskCode.LIQUIDATION_BUFFER)

        display_used = {field: _display_sum(terms) for field, terms in used_terms.items()}
        utilization = {field: display_used[field] / request.equity for field in display_used}
        utilization.update(
            {
                "leverage": request.leverage / self.max_leverage,
                "concurrent_manual_intents": Decimal(snapshot.manual_intents + 1)
                / Decimal(self.max_manual_intents),
                "daily_loss": snapshot.daily_loss,
                "drawdown": snapshot.drawdown,
            }
        )
        remaining = {
            field: _exact_remaining(limits[field], used_terms[field]) for field in used_terms
        }
        remaining.update(
            {
                "leverage": _exact_remaining(self.max_leverage, (request.leverage,)),
                "concurrent_manual_intents": Decimal(
                    self.max_manual_intents - snapshot.manual_intents - 1
                ),
                "daily_loss": _exact_remaining(self.daily_loss_ratio, (snapshot.daily_loss,)),
                "drawdown": _exact_remaining(self.drawdown_ratio, (snapshot.drawdown,)),
            }
        )
        return RiskDecision(not codes, tuple(dict.fromkeys(codes)), utilization, remaining)


def _stop_precedes_liquidation(request: RiskRequest) -> bool:
    if request.liquidation_price is None or request.liquidation_price <= 0:
        return False
    if request.direction is PositionDirection.LONG:
        boundary = request.liquidation_price * (Decimal(1) + request.liquidation_buffer)
        return request.stop_price > boundary
    boundary = request.liquidation_price * (Decimal(1) - request.liquidation_buffer)
    return request.stop_price < boundary


def _liquidation_direction_valid(request: RiskRequest) -> bool:
    if (
        request.liquidation_price is None
        or request.mark_price is None
        or request.liquidation_price <= 0
        or request.mark_price <= 0
    ):
        return False
    if request.direction is PositionDirection.LONG:
        return request.liquidation_price < request.mark_price
    return request.liquidation_price > request.mark_price


def _valid_request_and_snapshot(request: RiskRequest, snapshot: RiskSnapshot) -> bool:
    request_numeric = (
        request.equity,
        request.planned_loss,
        request.spot_budget,
        request.futures_margin,
        request.futures_notional,
        request.leverage,
        request.gap_stressed_loss,
        request.stop_price,
        request.liquidation_buffer,
    )
    snapshot_numeric = (
        snapshot.aggregate_open_risk,
        snapshot.spot_budget,
        snapshot.futures_margin,
        snapshot.futures_notional,
        snapshot.daily_loss,
        snapshot.drawdown,
    )
    if any(not _nonnegative_finite(value) for value in request_numeric + snapshot_numeric):
        return False
    if request.equity <= 0 or request.leverage <= 0 or request.stop_price <= 0:
        return False
    if not _valid_market(request.market) or not _valid_direction(request.direction):
        return False
    if request.market is MarketType.SPOT:
        if (
            request.direction is not PositionDirection.LONG
            or request.leverage != Decimal(1)
            or request.futures_margin != 0
            or request.futures_notional != 0
            or request.liquidation_price is not None
            or request.mark_price is not None
            or request.liquidation_buffer != 0
            or request.trigger_basis is not None
        ):
            return False
    elif (
        request.spot_budget != 0
        or request.futures_notional != request.futures_margin * request.leverage
    ):
        return False
    if not request.symbol or not request.base_asset:
        return False
    if isinstance(snapshot.manual_intents, bool) or not isinstance(snapshot.manual_intents, int):
        return False
    if snapshot.manual_intents < 0 or not isinstance(snapshot.external_or_orphaned, bool):
        return False
    liquidation_valid = request.liquidation_price is None or _nonnegative_finite(
        request.liquidation_price
    )
    mark_valid = request.mark_price is None or _nonnegative_finite(request.mark_price)
    if not liquidation_valid or not mark_valid:
        return False
    if request.market is MarketType.PERPETUAL:
        return (
            request.liquidation_price is not None
            and request.mark_price is not None
            and request.liquidation_price > 0
            and request.mark_price > 0
        )
    return True


def _nonnegative_finite(value: object) -> bool:
    return (
        isinstance(value, Decimal)
        and value.is_finite()
        and _decimal_magnitude_supported(value)
        and _decimal_precision_supported(value)
        and value >= 0
    )


def _decimal_magnitude_supported(value: Decimal) -> bool:
    return value.is_zero() or abs(value.adjusted()) <= _MAX_INPUT_ADJUSTED_EXPONENT


def _decimal_precision_supported(value: Decimal) -> bool:
    if value.is_zero():
        return True
    digits = value.as_tuple().digits
    significant_end = len(digits)
    while significant_end > 0 and digits[significant_end - 1] == 0:
        significant_end -= 1
    return significant_end <= _MAX_INPUT_SIGNIFICANT_DIGITS


def _exact_sum_exceeds_limit(values: tuple[Decimal, ...], limit: Decimal) -> bool:
    """Compare a nonnegative sum to its limit without Decimal-context rounding."""
    encoded_values = tuple(_coefficient_and_exponent(value) for value in values)
    limit_coefficient, limit_exponent = _coefficient_and_exponent(limit)
    common_exponent = limit_exponent
    for _, exponent in encoded_values:
        common_exponent = min(common_exponent, exponent)
    used_coefficient: int = 0
    for coefficient, exponent in encoded_values:
        used_coefficient += coefficient * 10 ** (exponent - common_exponent)
    aligned_limit: int = limit_coefficient * 10 ** (limit_exponent - common_exponent)
    return used_coefficient > aligned_limit


def _exact_remaining(limit: Decimal, values: tuple[Decimal, ...]) -> Decimal:
    """Subtract every used component exactly across the supported exponent span."""
    with localcontext(_EXACT_DECIMAL_CONTEXT):
        remaining = _canonical_decimal(limit)
        for value in values:
            remaining += _canonical_decimal(value).copy_negate()
        return remaining


def _display_sum(values: tuple[Decimal, ...]) -> Decimal:
    """Build bounded-precision utilization input; never use it for authorization."""
    total = Decimal(0)
    for value in values:
        total += _canonical_decimal(value)
    return total


def _coefficient_and_exponent(value: Decimal) -> tuple[int, int]:
    canonical = _canonical_decimal(value)
    parts = canonical.as_tuple()
    if not isinstance(parts.exponent, int):
        raise InvalidOperation
    coefficient = 0
    for digit in parts.digits:
        coefficient = coefficient * 10 + digit
    return (-coefficient if parts.sign else coefficient), parts.exponent


def _canonical_decimal(value: Decimal) -> Decimal:
    if value.is_zero():
        return Decimal(0)
    parts = value.as_tuple()
    if not isinstance(parts.exponent, int):
        raise InvalidOperation
    significant_end = len(parts.digits)
    while significant_end > 0 and parts.digits[significant_end - 1] == 0:
        significant_end -= 1
    trailing_zeros = len(parts.digits) - significant_end
    return Decimal(
        (
            parts.sign,
            parts.digits[:significant_end],
            parts.exponent + trailing_zeros,
        )
    )


def _valid_market(value: object) -> bool:
    return isinstance(value, MarketType)


def _valid_direction(value: object) -> bool:
    return isinstance(value, PositionDirection)
