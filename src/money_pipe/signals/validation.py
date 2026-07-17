"""Fail-closed semantic validation for parsed signals."""

from dataclasses import replace
from decimal import Decimal
from itertools import pairwise
from statistics import median

from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.signals.models import (
    ParsedSignal,
    SignalErrorCode,
    SignalStatus,
    SourcedPrice,
    SourceSpan,
    signal_error,
)

_ONE = Decimal(1)
_HALF = Decimal("0.50")
_FIVE = Decimal(5)


def validate_signal(signal: ParsedSignal, context: object | None = None) -> ParsedSignal:
    """Apply grammar-only invariants; metadata and quote context are later-stage concerns."""
    del context
    errors = list(signal.errors)

    if signal.symbol is None:
        errors.append(signal_error(SignalErrorCode.AMBIGUOUS_SYMBOL, field="symbol"))
    if signal.direction is None:
        errors.append(signal_error(SignalErrorCode.MISSING_DIRECTION, field="direction"))
    if len(signal.market_candidates) != 1:
        errors.append(signal_error(SignalErrorCode.AMBIGUOUS_MARKET, field="market"))

    market = signal.market_candidates[0] if len(signal.market_candidates) == 1 else None
    if market is MarketType.PERPETUAL:
        if (
            signal.leverage_lower is None
            or signal.leverage_upper is None
            or signal.leverage_lower <= 0
            or signal.leverage_lower > signal.leverage_upper
        ):
            errors.append(signal_error(SignalErrorCode.INVALID_LEVERAGE, field="leverage"))
    elif market is MarketType.SPOT:
        if signal.direction is PositionDirection.SHORT:
            errors.append(signal_error(SignalErrorCode.SPOT_SHORT_NOT_ALLOWED, field="direction"))
        if signal.leverage_lower is not None or signal.leverage_upper is not None:
            errors.append(signal_error(SignalErrorCode.SPOT_LEVERAGE_NOT_ALLOWED, field="leverage"))

    if not signal.entries:
        errors.append(signal_error(SignalErrorCode.MISSING_ENTRY, field="entries"))
    if not signal.targets:
        errors.append(signal_error(SignalErrorCode.MISSING_TARGET, field="targets"))
    if signal.stop is None:
        errors.append(signal_error(SignalErrorCode.MISSING_STOP, field="stop"))
    if signal.current_price_condition is None:
        errors.append(
            signal_error(
                SignalErrorCode.MISSING_CURRENT_PRICE_CONDITION,
                field="current_price_condition",
            )
        )

    all_prices = (*signal.entries, *signal.targets)
    if signal.stop is not None:
        all_prices = (*all_prices, signal.stop)
    if any(item.value <= 0 for item in all_prices):
        offending = next(item for item in all_prices if item.value <= 0)
        errors.append(
            signal_error(
                SignalErrorCode.NONPOSITIVE_PRICE,
                field="price",
                source_span=offending.span,
            )
        )
    if not _weights_are_valid(signal.entries) or not _weights_are_valid(signal.targets):
        errors.append(signal_error(SignalErrorCode.WEIGHT_MISMATCH, field="weights"))
    if not _price_ladder_is_valid(signal):
        errors.append(signal_error(SignalErrorCode.INVALID_PRICE_LADDER, field="price_ladder"))
    if (outlier_span := _target_outlier_span(signal.targets)) is not None:
        errors.append(
            signal_error(
                SignalErrorCode.PRICE_OUTLIER_V1,
                field="targets",
                source_span=outlier_span,
            )
        )

    unique_errors = tuple(dict.fromkeys(errors))
    return replace(
        signal,
        status=SignalStatus.VALID if not unique_errors else SignalStatus.REJECTED,
        errors=unique_errors,
    )


def _weights_are_valid(items: tuple[SourcedPrice, ...]) -> bool:
    weights = tuple(item.weight for item in items)
    if not any(weight is not None for weight in weights):
        return True
    return (
        all(weight is not None and weight > 0 for weight in weights)
        and sum((weight for weight in weights if weight is not None), start=Decimal(0)) == _ONE
    )


def _price_ladder_is_valid(signal: ParsedSignal) -> bool:
    if signal.direction is None or not signal.entries or not signal.targets or signal.stop is None:
        return False
    entries = tuple(item.value for item in signal.entries)
    targets = tuple(item.value for item in signal.targets)
    if signal.direction is PositionDirection.LONG:
        return (
            _strictly_descending((*entries, signal.stop.value))
            and _strictly_ascending(targets)
            and targets[0] > entries[0]
        )
    return (
        _strictly_ascending((*entries, signal.stop.value))
        and _strictly_descending(targets)
        and targets[0] < entries[0]
    )


def _strictly_ascending(values: tuple[Decimal, ...]) -> bool:
    return all(left < right for left, right in pairwise(values))


def _strictly_descending(values: tuple[Decimal, ...]) -> bool:
    return all(left > right for left, right in pairwise(values))


def _target_outlier_span(targets: tuple[SourcedPrice, ...]) -> SourceSpan | None:
    if len(targets) < 2 or any(item.value <= 0 for item in targets):
        return None
    values = tuple(item.value for item in targets)
    gaps = tuple(abs(right - left) / min(left, right) for left, right in pairwise(values))
    for index, gap in enumerate(gaps):
        if gap > _HALF:
            return targets[index + 1].span
        other_gaps = gaps[:index] + gaps[index + 1 :]
        if len(other_gaps) >= 2 and gap > _FIVE * median(other_gaps):
            return targets[index + 1].span
    return None
