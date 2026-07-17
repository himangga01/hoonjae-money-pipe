"""Deterministic SIGNAL_GRAMMAR_V1 Telegram parser."""

import re
from decimal import Decimal, InvalidOperation

from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.signals.blocks import CurrencyBlock, CurrencyBlockKind, split_currency_blocks
from money_pipe.signals.models import (
    CurrentPriceCondition,
    ParsedSignal,
    SignalError,
    SignalErrorCode,
    SignalStatus,
    SourcedPrice,
    SourceSpan,
    signal_error,
)
from money_pipe.signals.validation import validate_signal

_SYMBOL_LINE = re.compile(r"(?im)^[ \t]*symbol[ \t]*:[ \t]*(.*?)[ \t]*$")
_SYMBOL_VALUE = re.compile(r"[A-Z0-9]+_USDT", re.IGNORECASE)
_DIRECTION_LINE = re.compile(r"(?im)^[ \t]*direction[ \t]*:[ \t]*(.*?)[ \t]*$")
_MARKET_LINE = re.compile(r"(?im)^[ \t]*market[ \t]*:[ \t]*(.*?)[ \t]*$")
_MARKET_VALUE = re.compile(r"\b(SPOT|PERPETUAL)\b", re.IGNORECASE)
_LEVERAGE = re.compile(r"(?im)^[ \t]*leverage[ \t]*:[ \t]*(.*?)[ \t]*$")
_RANGE = re.compile(r"^[ \t]*([+-]?\d+(?:\.\d+)?)[ \t]*(?:-[ \t]*([+-]?\d+(?:\.\d+)?))?[ \t]*$")
_PRICE_LINE = {
    "entry": re.compile(
        r"(?im)^[ \t]*entry[ \t]*:[ \t]*([+-]?\d+(?:\.\d+)?)"
        r"(?:[ \t]*@[ \t]*([+-]?\d+(?:\.\d+)?)[ \t]*%?)?[ \t]*$"
    ),
    "target": re.compile(
        r"(?im)^[ \t]*target[ \t]*:[ \t]*([+-]?\d+(?:\.\d+)?)"
        r"(?:[ \t]*@[ \t]*([+-]?\d+(?:\.\d+)?)[ \t]*%?)?[ \t]*$"
    ),
    "stop": re.compile(r"(?im)^[ \t]*stop[ \t]*:[ \t]*([+-]?\d+(?:\.\d+)?)[ \t]*$"),
}
_CONDITION = re.compile(r"(?im)^[ \t]*condition[ \t]*:[ \t]*(.*?)[ \t]*$")


def parse_signal(text: object) -> ParsedSignal:
    """Parse one message deterministically and return a rejected value on user errors."""
    if not isinstance(text, str):
        return _empty_result(errors=(signal_error(SignalErrorCode.INVALID_INPUT),))

    blocks = split_currency_blocks(text)
    usdt_blocks = tuple(block for block in blocks if block.kind is CurrencyBlockKind.USDT)
    excluded = tuple(block.span for block in blocks if block.kind is CurrencyBlockKind.KRW)
    if not usdt_blocks:
        return _empty_result(
            errors=(signal_error(SignalErrorCode.MISSING_USDT_BLOCK),),
            excluded_spans=excluded,
        )

    errors: list[SignalError] = []
    if len(usdt_blocks) != 1:
        errors.append(signal_error(SignalErrorCode.AMBIGUOUS_USDT_BLOCK))
    block = usdt_blocks[0]

    symbol_lines = tuple(_SYMBOL_LINE.finditer(block.text))
    symbol = None
    if len(symbol_lines) == 1 and _SYMBOL_VALUE.fullmatch(symbol_lines[0].group(1)):
        symbol = symbol_lines[0].group(1).upper()
    else:
        errors.append(signal_error(SignalErrorCode.AMBIGUOUS_SYMBOL, field="symbol"))

    direction_lines = tuple(_DIRECTION_LINE.finditer(block.text))
    direction = _parse_direction(direction_lines)
    if direction is None:
        errors.append(signal_error(SignalErrorCode.MISSING_DIRECTION, field="direction"))

    market_candidates = _parse_markets(block)
    leverage_lower, leverage_upper = _parse_leverage(block, errors)
    entries = _parse_prices(block, "entry", errors)
    targets = _parse_prices(block, "target", errors)
    stops = _parse_prices(block, "stop", errors)
    if len(stops) > 1:
        errors.append(signal_error(SignalErrorCode.MISSING_STOP, field="stop"))
    stop = stops[0] if len(stops) == 1 else None
    condition = _parse_condition(block)

    parsed = ParsedSignal(
        status=SignalStatus.REJECTED,
        symbol=symbol,
        direction=direction,
        market_candidates=market_candidates,
        leverage_lower=leverage_lower,
        leverage_upper=leverage_upper,
        selected_leverage=leverage_lower,
        entries=entries,
        targets=targets,
        stop=stop,
        current_price_condition=condition,
        excluded_spans=excluded,
        errors=tuple(dict.fromkeys(errors)),
    )
    return validate_signal(parsed)


def _empty_result(
    *,
    errors: tuple[SignalError, ...],
    excluded_spans: tuple[SourceSpan, ...] = (),
) -> ParsedSignal:
    return ParsedSignal(
        status=SignalStatus.REJECTED,
        symbol=None,
        direction=None,
        market_candidates=(),
        leverage_lower=None,
        leverage_upper=None,
        selected_leverage=None,
        entries=(),
        targets=(),
        stop=None,
        current_price_condition=None,
        excluded_spans=excluded_spans,
        errors=errors,
    )


def _parse_direction(matches: tuple[re.Match[str], ...]) -> PositionDirection | None:
    if len(matches) != 1:
        return None
    try:
        return PositionDirection(matches[0].group(1).upper())
    except ValueError:
        return None


def _parse_markets(block: CurrencyBlock) -> tuple[MarketType, ...]:
    lines = tuple(_MARKET_LINE.finditer(block.text))
    if len(lines) != 1:
        return ()
    return tuple(
        MarketType(match.group(1).upper()) for match in _MARKET_VALUE.finditer(lines[0].group(1))
    )


def _parse_leverage(
    block: CurrencyBlock, errors: list[SignalError]
) -> tuple[Decimal | None, Decimal | None]:
    lines = tuple(_LEVERAGE.finditer(block.text))
    if not lines:
        return None, None
    if len(lines) != 1 or (match := _RANGE.fullmatch(lines[0].group(1))) is None:
        errors.append(signal_error(SignalErrorCode.INVALID_LEVERAGE, field="leverage"))
        return None, None
    lower = _decimal(match.group(1), errors, SignalErrorCode.INVALID_LEVERAGE)
    upper = _decimal(match.group(2) or match.group(1), errors, SignalErrorCode.INVALID_LEVERAGE)
    return lower, upper


def _parse_prices(
    block: CurrencyBlock,
    field: str,
    errors: list[SignalError],
) -> tuple[SourcedPrice, ...]:
    result: list[SourcedPrice] = []
    for match in _PRICE_LINE[field].finditer(block.text):
        value = _decimal(match.group(1), errors, SignalErrorCode.NONPOSITIVE_PRICE)
        if value is None:
            continue
        weight_raw = match.group(2) if match.lastindex and match.lastindex >= 2 else None
        weight = _decimal(weight_raw, errors, SignalErrorCode.WEIGHT_MISMATCH)
        if weight is not None:
            weight /= Decimal(100)
        result.append(
            SourcedPrice(
                value=value,
                weight=weight,
                span=SourceSpan(
                    block.content_start + match.start(1),
                    block.content_start + match.end(1),
                ),
            )
        )
    return tuple(result)


def _parse_condition(block: CurrencyBlock) -> CurrentPriceCondition | None:
    lines = tuple(_CONDITION.finditer(block.text))
    if len(lines) != 1:
        return None
    normalized = " ".join(lines[0].group(1).strip().casefold().split())
    if normalized in {"quoted only", "\uc81c\uc2dc\uac00"}:
        return CurrentPriceCondition.QUOTED_ONLY
    if normalized in {
        "quoted or current",
        "\uc81c\uc2dc\uac00 \ud639\uc740 \ud604\uc7ac\uac00",
        "\uc81c\uc2dc\uac00 \ub610\ub294 \ud604\uc7ac\uac00",
    }:
        return CurrentPriceCondition.QUOTED_OR_CURRENT
    return None


def _decimal(
    raw: str | None,
    errors: list[SignalError],
    code: SignalErrorCode,
) -> Decimal | None:
    if raw is None:
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        errors.append(signal_error(code))
        return None
    if not value.is_finite():
        errors.append(signal_error(code))
        return None
    return value
