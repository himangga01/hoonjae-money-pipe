"""Decimal, UTC, and directional quantization value policies."""

from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal, InvalidOperation

from money_pipe.domain.enums import OrderSide, PositionDirection
from money_pipe.domain.errors import DecimalValueError, QuantizationError, UtcDatetimeError

type DecimalInput = str | int


def decimal_from(value: DecimalInput) -> Decimal:
    """Create a finite Decimal from an exact string or integer representation."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise DecimalValueError("string_or_integer_decimal_required")
    if isinstance(value, str) and (not value or value != value.strip()):
        raise DecimalValueError("string_or_integer_decimal_required")
    try:
        result = Decimal(value)
    except InvalidOperation, ValueError:
        raise DecimalValueError("valid_decimal_required") from None
    if not result.is_finite():
        raise DecimalValueError("finite_decimal_required")
    return result


def D(value: DecimalInput) -> Decimal:  # noqa: N802
    """Concise alias used by formulas that still enforces exact input."""
    return decimal_from(value)


def ensure_utc(value: datetime) -> datetime:
    """Require an aware datetime whose effective offset is exactly UTC."""
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise UtcDatetimeError("utc_datetime_required")
    return value


def quantize_quantity(value: Decimal, quantum: Decimal) -> Decimal:
    """Round signed quantity toward zero using fresh market metadata."""
    _require_finite(value)
    _require_positive_quantum(quantum)
    result = _round_to_quantum(value, quantum, rounding=ROUND_DOWN)
    if result.is_zero():
        raise QuantizationError("dust_quantity")
    return result


def quantize_entry_price(price: Decimal, tick: Decimal, side: OrderSide) -> Decimal:
    """Round entry away from chasing: buy down and sell up."""
    _require_positive_market_value(price)
    _require_positive_quantum(tick)
    if not isinstance(side, OrderSide):
        raise QuantizationError("order_side_required")
    rounding = ROUND_FLOOR if side is OrderSide.BUY else ROUND_CEILING
    result = _round_to_quantum(price, tick, rounding=rounding)
    if result.is_zero():
        raise QuantizationError("dust_price")
    return result


def quantize_stop_trigger(
    trigger: Decimal,
    tick: Decimal,
    direction: PositionDirection,
) -> Decimal:
    """Round a stop toward earlier protection for the exposure direction."""
    _require_positive_market_value(trigger)
    _require_positive_quantum(tick)
    if not isinstance(direction, PositionDirection):
        raise QuantizationError("position_direction_required")
    rounding = ROUND_CEILING if direction is PositionDirection.LONG else ROUND_FLOOR
    result = _round_to_quantum(trigger, tick, rounding=rounding)
    if result.is_zero():
        raise QuantizationError("dust_price")
    return result


def canonical_decimal_text(value: Decimal) -> str:
    """Render a finite Decimal as minimal fixed-point text for hashing."""
    _require_finite(value)
    if value.is_zero():
        return "0"
    fixed = format(value, "f")
    if "." in fixed:
        fixed = fixed.rstrip("0").rstrip(".")
    return fixed


def _round_to_quantum(value: Decimal, quantum: Decimal, *, rounding: str) -> Decimal:
    units = (value / quantum).to_integral_value(rounding=rounding)
    result = units * quantum
    return Decimal(0) if result.is_zero() else result


def _require_finite(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise QuantizationError("finite_decimal_required")


def _require_positive_market_value(value: Decimal) -> None:
    _require_finite(value)
    if value <= 0:
        raise QuantizationError("positive_market_value_required")


def _require_positive_quantum(quantum: Decimal) -> None:
    if not isinstance(quantum, Decimal) or not quantum.is_finite() or quantum <= 0:
        raise QuantizationError("positive_finite_quantum_required")
