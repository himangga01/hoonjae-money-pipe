"""Property tests for deterministic signal validation invariants."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from money_pipe.signals.models import SignalErrorCode, SignalStatus
from money_pipe.signals.parser import parse_signal


def _long_signal(
    *,
    leverage: str = "2-3",
    market: str = "PERPETUAL",
    entries: tuple[str, str] = ("10", "9"),
    targets: tuple[str, ...] = ("12", "14", "16"),
    stop: str = "8",
) -> str:
    target_lines = "\n".join(f"target: {target}" for target in targets)
    return (
        "/USDT\n"
        "symbol: TEST_USDT\n"
        "direction: LONG\n"
        f"market: {market}\n"
        f"leverage: {leverage}\n"
        f"entry: {entries[0]} @ 50%\n"
        f"entry: {entries[1]} @ 50%\n"
        f"{target_lines}\n"
        f"stop: {stop}\n"
        "condition: quoted only\n"
    )


@pytest.mark.property
@given(
    krw_number=st.integers(min_value=0, max_value=10**30),
    krw_label=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd")),
        min_size=1,
        max_size=24,
    ),
)
def test_krw_block_never_changes_usdt_order_fields(krw_number: int, krw_label: str) -> None:
    base = _long_signal()
    mutated = f"{base}/원화\nnote: {krw_label}\nentry: {krw_number}\n"

    expected = parse_signal(base)
    actual = parse_signal(mutated)

    assert actual.order_fields == expected.order_fields
    assert actual.order_fields_hash == expected.order_fields_hash


@pytest.mark.property
@given(
    entry_high=st.integers(min_value=3, max_value=1_000_000),
    entry_gap=st.integers(min_value=1, max_value=1_000),
    stop_gap=st.integers(min_value=1, max_value=1_000),
    target_gap=st.integers(min_value=1, max_value=1_000),
)
def test_valid_long_price_ladders_are_accepted(
    entry_high: int, entry_gap: int, stop_gap: int, target_gap: int
) -> None:
    high = Decimal(entry_high + entry_gap + stop_gap)
    low = high - entry_gap
    stop = low - stop_gap
    bounded_target_gap = Decimal(1 + target_gap % int(high))
    targets = tuple(str(high + bounded_target_gap * index) for index in range(1, 4))
    text = _long_signal(
        entries=(str(high), str(low)),
        targets=targets,
        stop=str(stop),
    )

    assert parse_signal(text).status is SignalStatus.VALID


@pytest.mark.property
@given(
    lower=st.integers(min_value=-100, max_value=100),
    upper=st.integers(min_value=-100, max_value=100),
)
def test_invalid_leverage_ranges_are_rejected(lower: int, upper: int) -> None:
    if 0 < lower <= upper:
        return

    signal = parse_signal(_long_signal(leverage=f"{lower}-{upper}"))

    assert signal.status is SignalStatus.REJECTED
    assert SignalErrorCode.INVALID_LEVERAGE in signal.error_codes


@pytest.mark.property
@given(separator=st.sampled_from([",", "/", " "]))
def test_multiple_market_candidates_are_rejected(separator: str) -> None:
    signal = parse_signal(_long_signal(market=f"SPOT{separator}PERPETUAL"))

    assert signal.status is SignalStatus.REJECTED
    assert SignalErrorCode.AMBIGUOUS_MARKET in signal.error_codes


@pytest.mark.property
@given(multiplier=st.integers(min_value=3, max_value=1_000_000))
def test_large_final_target_gap_is_rejected_as_outlier(multiplier: int) -> None:
    signal = parse_signal(_long_signal(targets=("12", "14", str(14 * multiplier))))

    assert signal.status is SignalStatus.REJECTED
    assert SignalErrorCode.PRICE_OUTLIER_V1 in signal.error_codes
