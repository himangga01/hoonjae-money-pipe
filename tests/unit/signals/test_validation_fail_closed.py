"""Fail-closed parser and semantic validation cases."""

from collections.abc import Iterable

import pytest

from money_pipe.signals.models import SignalErrorCode, SignalStatus, SourceSpan
from money_pipe.signals.parser import parse_signal


def _signal(
    *,
    symbol: str = "TEST_USDT",
    direction: str = "LONG",
    market: str = "PERPETUAL",
    leverage: str | None = "2-3",
    entries: Iterable[str] = ("10 @ 50%", "9 @ 50%"),
    targets: Iterable[str] = ("12", "14", "16"),
    stops: Iterable[str] = ("8",),
    condition: str | None = "quoted only",
) -> str:
    lines = [
        "/USDT",
        f"symbol: {symbol}",
        f"direction: {direction}",
        f"market: {market}",
    ]
    if leverage is not None:
        lines.append(f"leverage: {leverage}")
    lines.extend(f"entry: {value}" for value in entries)
    lines.extend(f"target: {value}" for value in targets)
    lines.extend(f"stop: {value}" for value in stops)
    if condition is not None:
        lines.append(f"condition: {condition}")
    return "\n".join(lines)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, SignalErrorCode.INVALID_INPUT),
        ("/KRW\nentry: 10", SignalErrorCode.MISSING_USDT_BLOCK),
        (
            f"{_signal()}\n{_signal()}",
            SignalErrorCode.AMBIGUOUS_USDT_BLOCK,
        ),
        (_signal(symbol="bad-symbol"), SignalErrorCode.AMBIGUOUS_SYMBOL),
        (f"{_signal()}\nsymbol: OTHER_USDT", SignalErrorCode.AMBIGUOUS_SYMBOL),
        (_signal(direction="SIDEWAYS"), SignalErrorCode.MISSING_DIRECTION),
        (f"{_signal()}\ndirection: SHORT", SignalErrorCode.MISSING_DIRECTION),
        (_signal(market="SPOT/PERPETUAL"), SignalErrorCode.AMBIGUOUS_MARKET),
        (_signal(leverage=None), SignalErrorCode.INVALID_LEVERAGE),
        (_signal(leverage="not-a-range"), SignalErrorCode.INVALID_LEVERAGE),
        (_signal(entries=()), SignalErrorCode.MISSING_ENTRY),
        (_signal(targets=()), SignalErrorCode.MISSING_TARGET),
        (_signal(stops=()), SignalErrorCode.MISSING_STOP),
        (_signal(stops=("8", "7")), SignalErrorCode.MISSING_STOP),
        (_signal(condition=None), SignalErrorCode.MISSING_CURRENT_PRICE_CONDITION),
        (_signal(condition="unknown"), SignalErrorCode.MISSING_CURRENT_PRICE_CONDITION),
        (_signal(entries=("0 @ 50%", "-1 @ 50%")), SignalErrorCode.NONPOSITIVE_PRICE),
        (_signal(entries=("10 @ 60%", "9 @ 50%")), SignalErrorCode.WEIGHT_MISMATCH),
        (_signal(entries=("9 @ 50%", "10 @ 50%")), SignalErrorCode.INVALID_PRICE_LADDER),
    ],
)
def test_invalid_signals_return_stable_error_codes(text: object, expected: SignalErrorCode) -> None:
    result = parse_signal(text)

    assert result.status is SignalStatus.REJECTED
    assert expected in result.error_codes
    assert all(
        error.safe_message == f"signal_validation:{error.code.value}" for error in result.errors
    )


@pytest.mark.unit
def test_spot_rejects_short_and_leverage_but_accepts_unleveraged_long() -> None:
    rejected = parse_signal(_signal(direction="SHORT", market="SPOT"))
    accepted = parse_signal(_signal(market="SPOT", leverage=None))

    assert SignalErrorCode.SPOT_SHORT_NOT_ALLOWED in rejected.error_codes
    assert SignalErrorCode.SPOT_LEVERAGE_NOT_ALLOWED in rejected.error_codes
    assert accepted.status is SignalStatus.VALID


@pytest.mark.unit
def test_valid_short_uses_inverse_price_ladders() -> None:
    result = parse_signal(
        _signal(
            direction="SHORT",
            entries=("10 @ 50%", "11 @ 50%"),
            targets=("9", "8", "7"),
            stops=("12",),
        )
    )

    assert result.status is SignalStatus.VALID


@pytest.mark.unit
def test_price_outlier_v1_uses_relative_median_rule_below_absolute_threshold() -> None:
    result = parse_signal(
        _signal(
            entries=("90 @ 50%", "80 @ 50%"),
            targets=("100", "101", "102", "108"),
            stops=("70",),
        )
    )

    assert SignalErrorCode.PRICE_OUTLIER_V1 in result.error_codes
    outlier = next(
        error for error in result.errors if error.code is SignalErrorCode.PRICE_OUTLIER_V1
    )
    assert outlier.field == "targets"
    assert outlier.source_span is not None


@pytest.mark.unit
def test_source_span_rejects_invalid_half_open_ranges() -> None:
    with pytest.raises(ValueError, match="valid_source_span_required"):
        SourceSpan(-1, 0)
    with pytest.raises(ValueError, match="valid_source_span_required"):
        SourceSpan(2, 1)
