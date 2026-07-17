"""Immutable values emitted by the SIGNAL_GRAMMAR_V1 parser."""

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.domain.values import canonical_decimal_text


class SignalStatus(StrEnum):
    """Fail-closed validation outcome."""

    VALID = "VALID"
    REJECTED = "REJECTED"


class CurrentPriceCondition(StrEnum):
    """Whether preview may substitute a fresh current quote."""

    QUOTED_ONLY = "QUOTED_ONLY"
    QUOTED_OR_CURRENT = "QUOTED_OR_CURRENT"


class SignalErrorCode(StrEnum):
    """Stable, secret-safe parser and validation error codes."""

    INVALID_INPUT = "INVALID_INPUT"
    MISSING_USDT_BLOCK = "MISSING_USDT_BLOCK"
    AMBIGUOUS_USDT_BLOCK = "AMBIGUOUS_USDT_BLOCK"
    AMBIGUOUS_SYMBOL = "AMBIGUOUS_SYMBOL"
    MISSING_DIRECTION = "MISSING_DIRECTION"
    AMBIGUOUS_MARKET = "AMBIGUOUS_MARKET"
    INVALID_LEVERAGE = "INVALID_LEVERAGE"
    SPOT_SHORT_NOT_ALLOWED = "SPOT_SHORT_NOT_ALLOWED"
    SPOT_LEVERAGE_NOT_ALLOWED = "SPOT_LEVERAGE_NOT_ALLOWED"
    MISSING_ENTRY = "MISSING_ENTRY"
    MISSING_TARGET = "MISSING_TARGET"
    MISSING_STOP = "MISSING_STOP"
    NONPOSITIVE_PRICE = "NONPOSITIVE_PRICE"
    WEIGHT_MISMATCH = "WEIGHT_MISMATCH"
    INVALID_PRICE_LADDER = "INVALID_PRICE_LADDER"
    PRICE_OUTLIER_V1 = "PRICE_OUTLIER_V1"
    MISSING_CURRENT_PRICE_CONDITION = "MISSING_CURRENT_PRICE_CONDITION"


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """Half-open absolute character range in the original message."""

    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError("valid_source_span_required")


@dataclass(frozen=True, slots=True)
class SignalError:
    """One stable rejection reason without echoing untrusted message content."""

    code: SignalErrorCode
    field: str | None
    source_span: SourceSpan | None
    safe_message: str


def signal_error(
    code: SignalErrorCode,
    *,
    field: str | None = None,
    source_span: SourceSpan | None = None,
) -> SignalError:
    """Build a safe structured error from closed values only."""
    return SignalError(
        code=code,
        field=field,
        source_span=source_span,
        safe_message=f"signal_validation:{code.value}",
    )


@dataclass(frozen=True, slots=True)
class SourcedPrice:
    """Exact decimal price, optional normalized weight, and its source span."""

    value: Decimal
    span: SourceSpan
    weight: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ParsedSignal:
    """Complete deterministic parser result, including rejected inputs."""

    status: SignalStatus
    symbol: str | None
    direction: PositionDirection | None
    market_candidates: tuple[MarketType, ...]
    leverage_lower: Decimal | None
    leverage_upper: Decimal | None
    selected_leverage: Decimal | None
    entries: tuple[SourcedPrice, ...]
    targets: tuple[SourcedPrice, ...]
    stop: SourcedPrice | None
    current_price_condition: CurrentPriceCondition | None
    excluded_spans: tuple[SourceSpan, ...]
    errors: tuple[SignalError, ...]

    @property
    def error_codes(self) -> tuple[SignalErrorCode, ...]:
        """Expose stable codes for branching without discarding structured details."""
        return tuple(error.code for error in self.errors)

    @property
    def order_fields(self) -> tuple[object, ...]:
        """Return order-relevant fields only; excluded blocks and spans never enter it."""
        return (
            self.symbol,
            None if self.direction is None else self.direction.value,
            tuple(item.value for item in self.market_candidates),
            _decimal_or_none(self.leverage_lower),
            _decimal_or_none(self.leverage_upper),
            _decimal_or_none(self.selected_leverage),
            tuple(
                (_decimal_or_none(item.value), _decimal_or_none(item.weight))
                for item in self.entries
            ),
            tuple(
                (_decimal_or_none(item.value), _decimal_or_none(item.weight))
                for item in self.targets
            ),
            None if self.stop is None else _decimal_or_none(self.stop.value),
            None if self.current_price_condition is None else self.current_price_condition.value,
        )

    @property
    def canonical_order_fields(self) -> bytes:
        """Encode order fields with stable primitive-only JSON."""
        return json.dumps(
            self.order_fields,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")

    @property
    def order_fields_hash(self) -> str:
        """Return the version-independent SHA-256 reference for order fields."""
        return f"sha256:{hashlib.sha256(self.canonical_order_fields).hexdigest()}"


def _decimal_or_none(value: Decimal | None) -> str | None:
    return None if value is None else canonical_decimal_text(value)
