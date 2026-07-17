"""Decimal and UTC value policies required by the trading domain."""

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from money_pipe.domain.enums import OrderSide, PositionDirection
from money_pipe.domain.errors import DecimalValueError, QuantizationError, UtcDatetimeError
from money_pipe.domain.values import (
    canonical_decimal_text,
    decimal_from,
    ensure_utc,
    quantize_entry_price,
    quantize_quantity,
    quantize_stop_trigger,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0.1", Decimal("0.1")), ("-42.500", Decimal("-42.500")), (7, Decimal(7))],
)
def test_decimal_is_created_without_binary_float(raw: str | int, expected: Decimal) -> None:
    assert decimal_from(raw) == expected


@pytest.mark.parametrize("raw", [0.1, True, "NaN", "Infinity", "-Infinity", "not-a-number"])
def test_decimal_rejects_float_bool_nonfinite_and_invalid_input(raw: object) -> None:
    with pytest.raises(DecimalValueError) as raised:
        decimal_from(raw)  # type: ignore[arg-type]

    assert str(raised.value) == raised.value.code
    assert repr(raw) not in str(raised.value)


def test_utc_datetime_requires_an_aware_zero_offset_value() -> None:
    value = datetime(2026, 7, 17, 9, 30, tzinfo=UTC)

    assert ensure_utc(value) is value

    with pytest.raises(UtcDatetimeError, match="utc_datetime_required"):
        ensure_utc(datetime(2026, 7, 17, 9, 30))  # noqa: DTZ001 - rejection fixture
    with pytest.raises(UtcDatetimeError, match="utc_datetime_required"):
        ensure_utc(datetime(2026, 7, 17, 18, 30, tzinfo=timezone(timedelta(hours=9))))


@given(
    value=st.decimals(
        min_value=Decimal("-1000000"),
        max_value=Decimal("1000000"),
        places=8,
        allow_nan=False,
        allow_infinity=False,
    ),
    step=st.sampled_from(
        [Decimal("0.0001"), Decimal("0.001"), Decimal("0.01"), Decimal("0.05"), Decimal("1")]
    ),
)
def test_quantity_quantization_is_always_toward_zero(value: Decimal, step: Decimal) -> None:
    assume(abs(value) >= step)
    result = quantize_quantity(value, step)

    assert abs(result) <= abs(value)
    assert abs(value - result) < step
    assert result / step == (result / step).to_integral_value()
    assert result == 0 or result.is_signed() == value.is_signed()


def test_entry_price_quantization_never_chases() -> None:
    price = Decimal("123.456")
    tick = Decimal("0.05")

    assert quantize_entry_price(price, tick, OrderSide.BUY) == Decimal("123.45")
    assert quantize_entry_price(price, tick, OrderSide.SELL) == Decimal("123.50")


@given(
    price=st.decimals(
        min_value=Decimal("0.00000001"),
        max_value=Decimal("1000000"),
        places=8,
        allow_nan=False,
        allow_infinity=False,
    ),
    tick=st.sampled_from(
        [Decimal("0.0001"), Decimal("0.001"), Decimal("0.01"), Decimal("0.05"), Decimal("1")]
    ),
)
def test_entry_price_direction_property(price: Decimal, tick: Decimal) -> None:
    assume(price >= tick)

    buy = quantize_entry_price(price, tick, OrderSide.BUY)
    sell = quantize_entry_price(price, tick, OrderSide.SELL)

    assert Decimal(0) < buy <= price <= sell
    assert price - buy < tick
    assert sell - price < tick
    assert buy / tick == (buy / tick).to_integral_value()
    assert sell / tick == (sell / tick).to_integral_value()


def test_stop_trigger_quantization_moves_toward_earlier_protection() -> None:
    trigger = Decimal("123.456")
    tick = Decimal("0.05")

    assert quantize_stop_trigger(trigger, tick, PositionDirection.LONG) == Decimal("123.50")
    assert quantize_stop_trigger(trigger, tick, PositionDirection.SHORT) == Decimal("123.45")


@given(
    trigger=st.decimals(
        min_value=Decimal("0.00000001"),
        max_value=Decimal("1000000"),
        places=8,
        allow_nan=False,
        allow_infinity=False,
    ),
    tick=st.sampled_from(
        [Decimal("0.0001"), Decimal("0.001"), Decimal("0.01"), Decimal("0.05"), Decimal("1")]
    ),
)
def test_stop_trigger_direction_property(trigger: Decimal, tick: Decimal) -> None:
    assume(trigger >= tick)

    long_or_spot = quantize_stop_trigger(trigger, tick, PositionDirection.LONG)
    short = quantize_stop_trigger(trigger, tick, PositionDirection.SHORT)

    assert Decimal(0) < short <= trigger <= long_or_spot
    assert trigger - short < tick
    assert long_or_spot - trigger < tick


@pytest.mark.parametrize("quantity", [Decimal("0"), Decimal("0.009"), Decimal("-0.009")])
def test_quantity_that_becomes_dust_is_rejected(quantity: Decimal) -> None:
    with pytest.raises(QuantizationError, match="dust_quantity"):
        quantize_quantity(quantity, Decimal("0.01"))


def test_entry_price_that_becomes_zero_is_rejected() -> None:
    with pytest.raises(QuantizationError, match="dust_price"):
        quantize_entry_price(Decimal("0.009"), Decimal("0.01"), OrderSide.BUY)

    with pytest.raises(QuantizationError, match="dust_price"):
        quantize_stop_trigger(Decimal("0.009"), Decimal("0.01"), PositionDirection.SHORT)


@pytest.mark.parametrize("step", [Decimal("0"), Decimal("-0.01"), Decimal("NaN")])
def test_quantization_rejects_invalid_step_without_echoing_values(step: Decimal) -> None:
    with pytest.raises(QuantizationError) as raised:
        quantize_quantity(Decimal("1.23"), step)

    assert str(raised.value) == "positive_finite_quantum_required"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("123.4500"), "123.45"),
        (Decimal("0E-8"), "0"),
        (Decimal("-0.000"), "0"),
        (Decimal("1E+6"), "1000000"),
    ],
)
def test_canonical_decimal_text_is_fixed_and_minimal(value: Decimal, expected: str) -> None:
    assert canonical_decimal_text(value) == expected
