"""Deterministic OHLCV_FALLBACK_V1 event replay."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.enums import OrderSide
from money_pipe.domain.values import canonical_decimal_text, ensure_utc
from money_pipe.research.costs import (
    BaseCostModel,
    CostScenario,
    CostScenarioName,
    apply_cost_scenario,
    scenario_by_name,
)
from money_pipe.research.manifest import ManifestError, canonical_hash

_ONE_PERCENT = Decimal("0.01")


class ExitReason(StrEnum):
    """Deterministic same-bar exit outcome."""

    STOP = "STOP"
    TARGET = "TARGET"


class FundingEffect(StrEnum):
    """Signed funding treatment for one replayed fill event."""

    NONE = "NONE"
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


@dataclass(frozen=True, slots=True)
class Bar:
    """One point-in-time market bar and its contemporaneous execution metadata."""

    opened_at: datetime
    available_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    venue_volume: Decimal
    tick_size: Decimal
    quanto_multiplier: Decimal

    def __post_init__(self) -> None:
        _utc(self.opened_at)
        _utc(self.available_at)
        for value in (
            self.open,
            self.high,
            self.low,
            self.close,
            self.venue_volume,
            self.tick_size,
            self.quanto_multiplier,
        ):
            if not isinstance(value, Decimal) or not value.is_finite():
                raise ManifestError("finite_bar_decimal_required")
        if self.high < max(self.open, self.close, self.low):
            raise ManifestError("invalid_ohlcv_bar")
        if self.low > min(self.open, self.close, self.high):
            raise ManifestError("invalid_ohlcv_bar")


@dataclass(frozen=True, slots=True)
class ReplayOrder:
    """One immutable signal-generated order."""

    order_id: str
    side: OrderSide
    quantity: Decimal
    limit_price: Decimal
    signal_bar_index: int
    maker: bool = True
    expires_after_bars: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.order_id, str) or not self.order_id:
            raise ManifestError("replay_order_id_required")
        if not isinstance(self.side, OrderSide):
            raise ManifestError("order_side_required")
        _positive_decimal(self.quantity)
        _positive_decimal(self.limit_price)
        _nonnegative_int(self.signal_bar_index, "nonnegative_signal_bar_required")
        if not isinstance(self.maker, bool):
            raise ManifestError("maker_flag_required")
        if self.expires_after_bars is not None:
            _nonnegative_int(self.expires_after_bars, "nonnegative_order_lifetime_required")


@dataclass(frozen=True, slots=True)
class ReplayFill:
    """One deterministic partial fill with explicit Decimal costs."""

    order_id: str
    bar_index: int
    occurred_at: datetime
    quantity: Decimal
    price: Decimal
    fee: Decimal
    slippage: Decimal
    funding: Decimal

    def payload(self) -> dict[str, object]:
        return {
            "bar_index": self.bar_index,
            "fee": canonical_decimal_text(self.fee),
            "funding": canonical_decimal_text(self.funding),
            "occurred_at": self.occurred_at.isoformat().replace("+00:00", "Z"),
            "order_id": self.order_id,
            "price": canonical_decimal_text(self.price),
            "quantity": canonical_decimal_text(self.quantity),
            "slippage": canonical_decimal_text(self.slippage),
        }


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """Stable replay output and retained provenance."""

    order_id: str
    fills: tuple[ReplayFill, ...]
    remaining_quantity: Decimal
    model_version: str
    cost_model_version: str
    cost_scenario: CostScenarioName
    source_hash: str
    timeframe: str
    input_hash: str
    event_hash: str


@dataclass(frozen=True, slots=True)
class ExitEvent:
    """Deterministic adverse-first exit with stressed stop-gap execution."""

    reason: ExitReason
    execution_price: Decimal
    stop_gap_multiplier: Decimal


def replay_ohlcv_fallback(
    order: ReplayOrder,
    bars: tuple[Bar, ...],
    *,
    base_costs: BaseCostModel,
    scenario: CostScenario | None = None,
    source_hash: str | None = None,
    timeframe: str = "unknown",
    funding_effect: FundingEffect | str = FundingEffect.NONE,
) -> ReplayResult:
    """Replay one order next-bar with trade-through and base-volume depth limits."""
    if not isinstance(order, ReplayOrder):
        raise ManifestError("replay_order_required")
    if not isinstance(bars, tuple) or not all(isinstance(bar, Bar) for bar in bars):
        raise ManifestError("ordered_bars_required")
    if tuple(sorted(bars, key=lambda bar: bar.opened_at)) != bars:
        raise ManifestError("chronological_bars_required")
    chosen = scenario or scenario_by_name(CostScenarioName.BASE)
    stressed_costs = apply_cost_scenario(base_costs, chosen)
    try:
        selected_funding_effect = FundingEffect(funding_effect)
    except (TypeError, ValueError) as exc:
        raise ManifestError("funding_effect_required") from exc
    for bar in bars:
        _validate_execution_metadata(bar)
    provenance = source_hash or canonical_hash([_bar_payload(bar) for bar in bars])
    if not is_canonical_sha256_reference(provenance):
        raise ManifestError("canonical_sha256_reference_required")
    if not isinstance(timeframe, str) or not timeframe:
        raise ManifestError("timeframe_required")

    eligible_index = (
        order.signal_bar_index
        + 1
        + chosen.signal_delay_bars
        + chosen.new_order_delay_bars
    )
    expiry_index = (
        None
        if order.expires_after_bars is None
        else (
            eligible_index
            + order.expires_after_bars
            + chosen.cancel_delay_bars
        )
    )
    remaining = order.quantity
    fills: list[ReplayFill] = []
    for bar_index, bar in enumerate(bars):
        if bar_index < eligible_index or remaining == 0:
            continue
        if expiry_index is not None and bar_index >= expiry_index:
            break
        if not _can_fill(order, bar):
            continue
        base_equivalent_volume = bar.venue_volume * bar.quanto_multiplier
        fill_cap = (
            base_equivalent_volume
            * _ONE_PERCENT
            * chosen.fill_depth_cap_multiplier
        )
        quantity = min(remaining, fill_cap)
        if quantity <= 0:
            continue
        spread_proxy = max(
            bar.tick_size,
            Decimal("0.10") * (bar.high - bar.low),
        )
        notional = quantity * order.limit_price
        funding = _funding_amount(
            notional,
            stressed_costs,
            selected_funding_effect,
        )
        fills.append(
            ReplayFill(
                order_id=order.order_id,
                bar_index=bar_index,
                occurred_at=bar.opened_at,
                quantity=quantity,
                price=order.limit_price,
                fee=notional * stressed_costs.fee_rate,
                funding=funding,
                slippage=(
                    notional * stressed_costs.slippage_rate
                    + quantity
                    * spread_proxy
                    * max(Decimal(0), chosen.slippage_multiplier - Decimal(1))
                ),
            )
        )
        remaining -= quantity

    input_payload = {
        "bars": [_bar_payload(bar) for bar in bars],
        "base_costs": base_costs.payload(),
        "cost_scenario": chosen.payload(),
        "funding_effect": selected_funding_effect.value,
        "model_version": "OHLCV_FALLBACK_V1",
        "order": _order_payload(order),
        "source_hash": provenance,
        "timeframe": timeframe,
    }
    return ReplayResult(
        order_id=order.order_id,
        fills=tuple(fills),
        remaining_quantity=remaining,
        model_version="OHLCV_FALLBACK_V1",
        cost_model_version="COST_STRESS_V1",
        cost_scenario=chosen.name,
        source_hash=provenance,
        timeframe=timeframe,
        input_hash=canonical_hash(input_payload),
        event_hash=canonical_hash([fill.payload() for fill in fills]),
    )


def adverse_exit_first(
    *,
    bar: Bar,
    side: OrderSide,
    stop_price: Decimal,
    target_price: Decimal,
) -> ExitReason | None:
    """Resolve a same-bar stop/target collision against the position owner."""
    if not isinstance(bar, Bar) or not isinstance(side, OrderSide):
        raise ManifestError("bar_and_side_required")
    _positive_decimal(stop_price)
    _positive_decimal(target_price)
    if side is OrderSide.BUY:
        stop_hit = bar.low <= stop_price
        target_hit = bar.high >= target_price
    else:
        stop_hit = bar.high >= stop_price
        target_hit = bar.low <= target_price
    if stop_hit:
        return ExitReason.STOP
    if target_hit:
        return ExitReason.TARGET
    return None


def adverse_exit_event(
    *,
    bar: Bar,
    side: OrderSide,
    stop_price: Decimal,
    target_price: Decimal,
    scenario: CostScenario | None = None,
) -> ExitEvent | None:
    """Resolve an exit and apply COST_STRESS_V1 stop-gap execution exactly once."""
    chosen = scenario or scenario_by_name(CostScenarioName.BASE)
    if not isinstance(chosen, CostScenario):
        raise ManifestError("cost_scenario_required")
    _validate_execution_metadata(bar)
    reason = adverse_exit_first(
        bar=bar,
        side=side,
        stop_price=stop_price,
        target_price=target_price,
    )
    if reason is None:
        return None
    execution_price = target_price
    if reason is ExitReason.STOP:
        if side is OrderSide.BUY:
            opening_gap = max(Decimal(0), stop_price - bar.open)
            execution_price = max(
                bar.tick_size,
                stop_price - opening_gap * chosen.stop_gap_multiplier,
            )
        else:
            opening_gap = max(Decimal(0), bar.open - stop_price)
            execution_price = stop_price + opening_gap * chosen.stop_gap_multiplier
    return ExitEvent(
        reason=reason,
        execution_price=execution_price,
        stop_gap_multiplier=chosen.stop_gap_multiplier,
    )


def _can_fill(order: ReplayOrder, bar: Bar) -> bool:
    if order.side is OrderSide.BUY:
        threshold = order.limit_price - bar.tick_size if order.maker else order.limit_price
        return bar.low <= threshold
    threshold = order.limit_price + bar.tick_size if order.maker else order.limit_price
    return bar.high >= threshold


def _validate_execution_metadata(bar: Bar) -> None:
    if (
        bar.venue_volume <= 0
        or bar.tick_size <= 0
        or bar.quanto_multiplier <= 0
    ):
        raise ManifestError("unverifiable_market_metadata")
    if bar.available_at > bar.opened_at:
        raise ManifestError("point_in_time_metadata_unavailable")


def _bar_payload(bar: Bar) -> dict[str, str]:
    return {
        "available_at": bar.available_at.isoformat().replace("+00:00", "Z"),
        "close": canonical_decimal_text(bar.close),
        "high": canonical_decimal_text(bar.high),
        "low": canonical_decimal_text(bar.low),
        "open": canonical_decimal_text(bar.open),
        "opened_at": bar.opened_at.isoformat().replace("+00:00", "Z"),
        "quanto_multiplier": canonical_decimal_text(bar.quanto_multiplier),
        "tick_size": canonical_decimal_text(bar.tick_size),
        "venue_volume": canonical_decimal_text(bar.venue_volume),
    }


def _order_payload(order: ReplayOrder) -> dict[str, object]:
    return {
        "expires_after_bars": order.expires_after_bars,
        "limit_price": canonical_decimal_text(order.limit_price),
        "maker": order.maker,
        "order_id": order.order_id,
        "quantity": canonical_decimal_text(order.quantity),
        "side": order.side.value,
        "signal_bar_index": order.signal_bar_index,
    }


def _funding_amount(
    notional: Decimal,
    costs: BaseCostModel,
    effect: FundingEffect,
) -> Decimal:
    if effect is FundingEffect.DEBIT:
        return notional * costs.funding_debit_rate
    if effect is FundingEffect.CREDIT:
        return -(notional * costs.funding_credit_rate)
    return Decimal(0)


def _utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except (TypeError, ValueError) as exc:
        raise ManifestError("utc_datetime_required") from exc


def _positive_decimal(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ManifestError("positive_finite_decimal_required")


def _nonnegative_int(value: int, code: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ManifestError(code)
