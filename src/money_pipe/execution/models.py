"""Closed execution-domain states and exact-value event records."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from money_pipe.domain.values import ensure_utc

_MAX_INPUT_ADJUSTED_EXPONENT = 10_000
_MAX_INPUT_SIGNIFICANT_DIGITS = 32


class IntentState(StrEnum):
    """Persisted order-intent lifecycle states from the approved data model."""

    RECEIVED = "RECEIVED"
    PARSED = "PARSED"
    VALIDATED = "VALIDATED"
    PREVIEWED = "PREVIEWED"
    CONFIRMED = "CONFIRMED"
    PERSISTED = "PERSISTED"
    SUBMITTING = "SUBMITTING"
    WORKING = "WORKING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    EXITING = "EXITING"
    COMPLETED = "COMPLETED"
    PAUSED = "PAUSED"
    FAILED = "FAILED"
    LATCHED_CRITICAL = "LATCHED_CRITICAL"


class OrderLegState(StrEnum):
    """Closed lifecycle for an intent-owned logical leg."""

    PLANNED = "PLANNED"
    SUBMITTING = "SUBMITTING"
    WORKING = "WORKING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    EXITING = "EXITING"
    EXITED = "EXITED"
    FAILED = "FAILED"
    LATCHED_CRITICAL = "LATCHED_CRITICAL"


class ExchangeOrderState(StrEnum):
    """Closed venue-order lifecycle; unknown outcomes await reconciliation."""

    CREATED = "CREATED"
    SUBMITTING = "SUBMITTING"
    UNKNOWN_IN_FLIGHT = "UNKNOWN_IN_FLIGHT"
    RECONCILING = "RECONCILING"
    WORKING = "WORKING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    LATCHED_CRITICAL = "LATCHED_CRITICAL"


class VenueOrderState(StrEnum):
    """Authoritative venue status, isolated from the local submission lifecycle."""

    UNKNOWN = "UNKNOWN"
    WORKING = "WORKING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class FillState(StrEnum):
    """Venue fills are immutable facts once recorded."""

    RECORDED = "RECORDED"


@dataclass(slots=True)
class OrderIntent:
    """The state-bearing, persisted intent identity used by the state machine."""

    intent_id: str
    correlation_id: str
    state: IntentState
    version: int
    updated_at: datetime

    def __post_init__(self) -> None:
        _require_ids(self.intent_id, self.correlation_id)
        _require_state(self.state, IntentState, "intent_state_required")
        _require_nonnegative(self.version, "intent_version_nonnegative")
        ensure_utc(self.updated_at)


@dataclass(slots=True)
class OrderLeg:
    """An intent-owned entry, target, stop, or emergency-exit leg."""

    leg_id: str
    intent_id: str
    state: OrderLegState
    requested_quantity: Decimal
    filled_quantity: Decimal
    updated_at: datetime

    def __post_init__(self) -> None:
        _require_ids(self.leg_id, self.intent_id)
        _require_state(self.state, OrderLegState, "leg_state_required")
        _require_nonnegative_decimal(self.requested_quantity, "leg_quantity_nonnegative")
        _require_nonnegative_decimal(self.filled_quantity, "leg_quantity_nonnegative")
        ensure_utc(self.updated_at)


@dataclass(slots=True)
class ExchangeOrder:
    """A state-bearing exchange order with version-aware venue updates."""

    exchange_order_id: str
    intent_id: str
    leg_id: str
    state: ExchangeOrderState
    version: int
    cumulative_fill: Decimal
    updated_at: datetime
    venue_state: VenueOrderState | None = None

    def __post_init__(self) -> None:
        _require_ids(self.exchange_order_id, self.intent_id, self.leg_id)
        _require_state(self.state, ExchangeOrderState, "order_state_required")
        if self.venue_state is None:
            self.venue_state = _default_venue_state(self.state)
        else:
            _require_state(self.venue_state, VenueOrderState, "venue_order_state_required")
        _require_nonnegative(self.version, "order_version_nonnegative")
        _require_nonnegative_decimal(self.cumulative_fill, "order_fill_nonnegative")
        ensure_utc(self.updated_at)


@dataclass(frozen=True, slots=True)
class Fill:
    """Immutable venue-fill event keyed by environment, account, and trade ID."""

    environment: str
    hashed_account: str
    gate_trade_id: str
    exchange_order_id: str
    intent_id: str
    leg_id: str
    state: FillState
    quantity: Decimal
    price: Decimal
    occurred_at: datetime
    received_at: datetime

    def __post_init__(self) -> None:
        _require_ids(
            self.environment,
            self.hashed_account,
            self.gate_trade_id,
            self.exchange_order_id,
            self.intent_id,
            self.leg_id,
        )
        _require_state(self.state, FillState, "fill_state_required")
        _require_positive_decimal(self.quantity, "fill_quantity_positive")
        _require_positive_decimal(self.price, "fill_price_positive")
        ensure_utc(self.occurred_at)
        ensure_utc(self.received_at)

    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.environment, self.hashed_account, self.gate_trade_id)


def _require_state(value: object, state_type: type[StrEnum], message: str) -> None:
    if not isinstance(value, state_type):
        raise ValueError(message)


def _default_venue_state(state: ExchangeOrderState) -> VenueOrderState:
    return {
        ExchangeOrderState.WORKING: VenueOrderState.WORKING,
        ExchangeOrderState.PARTIALLY_FILLED: VenueOrderState.PARTIALLY_FILLED,
        ExchangeOrderState.FILLED: VenueOrderState.FILLED,
        ExchangeOrderState.CANCELLED: VenueOrderState.CANCELLED,
        ExchangeOrderState.FAILED: VenueOrderState.FAILED,
        ExchangeOrderState.LATCHED_CRITICAL: VenueOrderState.FAILED,
    }.get(state, VenueOrderState.UNKNOWN)


def _require_ids(*values: str) -> None:
    if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
        raise ValueError("nonempty_id_required")


def _require_nonnegative(value: int, message: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(message)


def _require_nonnegative_decimal(value: Decimal, message: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(message)
    _require_supported_decimal(value)


def _require_positive_decimal(value: Decimal, message: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(message)
    _require_supported_decimal(value)


def _require_supported_decimal(value: Decimal) -> None:
    if not value.is_zero() and abs(value.adjusted()) > _MAX_INPUT_ADJUSTED_EXPONENT:
        raise ValueError("decimal_magnitude_out_of_range")
    if _significant_digit_count(value) > _MAX_INPUT_SIGNIFICANT_DIGITS:
        raise ValueError("decimal_precision_out_of_range")


def _significant_digit_count(value: Decimal) -> int:
    if value.is_zero():
        return 0
    digits = value.as_tuple().digits
    significant_end = len(digits)
    while significant_end > 0 and digits[significant_end - 1] == 0:
        significant_end -= 1
    return significant_end
