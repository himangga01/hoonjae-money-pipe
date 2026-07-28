"""Deterministic, secret-safe Telegram trade reporting."""

import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.enums import OrderSide
from money_pipe.domain.values import canonical_decimal_text
from money_pipe.execution.gate_result import (
    GateCostKind,
    GateOrderDisposition,
    GateOrderResult,
    GateVenueState,
    VenueOrderState,
)
from money_pipe.reporting.preview import (
    ReportContext,
    ReportingError,
    _context_lines,
    _require_decimals,
    _require_safe_symbol,
)

_DELAY_THRESHOLD_MS = 5_000
_CURRENCY = re.compile(r"[A-Z0-9]{2,16}\Z")


class OrderReportStatus(StrEnum):
    """Closed order states exposed by a trade report."""

    PENDING = "PENDING"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class ReportHealth(StrEnum):
    """Closed operational health levels exposed to Telegram."""

    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    CRITICAL = "CRITICAL"
    CRITICAL_LIQUIDATION = "CRITICAL_LIQUIDATION"
    CRITICAL_ADL = "CRITICAL_ADL"


@dataclass(frozen=True, slots=True)
class CurrencyAmount:
    """One aggregated fee or rebate amount in its original currency."""

    currency: str
    amount: Decimal

    def __post_init__(self) -> None:
        if (
            not isinstance(self.currency, str)
            or _CURRENCY.fullmatch(self.currency) is None
        ):
            raise ReportingError("canonical_cost_currency_required")
        _require_decimals(self.amount)
        if self.amount <= 0:
            raise ReportingError("positive_cost_amount_required")


@dataclass(frozen=True, slots=True)
class TradeReport:
    """Validated aggregate order, fill, cost, PnL, and health report."""

    context: ReportContext
    symbol: str
    order_reference: str
    order_status: OrderReportStatus
    side: OrderSide
    order_quantity: Decimal
    fill_count: int
    filled_quantity: Decimal
    average_fill_price: Decimal | None
    fee: Decimal
    slippage: Decimal
    planned_loss: Decimal
    gap_stressed_loss: Decimal
    funding: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    health: ReportHealth
    latency_ms: int
    order_venue_quantity: Decimal | None = None
    order_economic_base_quantity: Decimal | None = None
    filled_venue_quantity: Decimal | None = None
    filled_economic_base_quantity: Decimal | None = None
    fee_breakdown: tuple[CurrencyAmount, ...] = ()
    rebate_breakdown: tuple[CurrencyAmount, ...] = ()
    fee_usdt_equivalent: Decimal | None = None

    def __post_init__(self) -> None:
        if self.order_venue_quantity is None:
            object.__setattr__(self, "order_venue_quantity", self.order_quantity)
        if self.order_economic_base_quantity is None:
            object.__setattr__(
                self,
                "order_economic_base_quantity",
                self.order_quantity,
            )
        if self.filled_venue_quantity is None:
            object.__setattr__(self, "filled_venue_quantity", self.filled_quantity)
        if self.filled_economic_base_quantity is None:
            object.__setattr__(
                self,
                "filled_economic_base_quantity",
                self.filled_quantity,
            )
        if not self.fee_breakdown and not self.rebate_breakdown:
            object.__setattr__(self, "fee_usdt_equivalent", self.fee)
        if not isinstance(self.context, ReportContext):
            raise ReportingError("report_context_required")
        _require_safe_symbol(self.symbol)
        if not isinstance(self.order_reference, str) or not is_canonical_sha256_reference(
            self.order_reference
        ):
            raise ReportingError("canonical_order_reference_required")
        if not isinstance(self.order_status, OrderReportStatus):
            raise ReportingError("order_status_required")
        if not isinstance(self.side, OrderSide):
            raise ReportingError("order_side_required")
        if not isinstance(self.health, ReportHealth):
            raise ReportingError("report_health_required")
        if self.order_status is OrderReportStatus.UNKNOWN and self.health is ReportHealth.HEALTHY:
            raise ReportingError("unknown_order_health_mismatch")
        if isinstance(self.fill_count, bool) or not isinstance(self.fill_count, int):
            raise ReportingError("nonnegative_fill_count_required")
        if self.fill_count < 0:
            raise ReportingError("nonnegative_fill_count_required")
        if isinstance(self.latency_ms, bool) or not isinstance(self.latency_ms, int):
            raise ReportingError("nonnegative_latency_required")
        if self.latency_ms < 0:
            raise ReportingError("nonnegative_latency_required")
        _require_decimals(
            self.order_quantity,
            self.filled_quantity,
            self.fee,
            self.slippage,
            self.planned_loss,
            self.gap_stressed_loss,
            self.funding,
            self.realized_pnl,
            self.unrealized_pnl,
            self.order_venue_quantity,
            self.order_economic_base_quantity,
            self.filled_venue_quantity,
            self.filled_economic_base_quantity,
        )
        if self.order_quantity <= 0:
            raise ReportingError("positive_order_quantity_required")
        if self.filled_quantity < 0:
            raise ReportingError("nonnegative_filled_quantity_required")
        if self.filled_quantity > self.order_quantity:
            raise ReportingError("filled_quantity_exceeds_order")
        if (
            self.order_venue_quantity <= 0
            or self.order_economic_base_quantity <= 0
            or self.filled_venue_quantity < 0
            or self.filled_economic_base_quantity < 0
            or self.filled_venue_quantity > self.order_venue_quantity
            or self.filled_economic_base_quantity
            > self.order_economic_base_quantity
        ):
            raise ReportingError("invalid_explicit_quantity_breakdown")
        _validate_currency_amounts(self.fee_breakdown)
        _validate_currency_amounts(self.rebate_breakdown)
        if self.fee_usdt_equivalent is not None:
            _require_decimals(self.fee_usdt_equivalent)
            if self.fee_usdt_equivalent != self.fee:
                raise ReportingError("fee_usdt_equivalent_mismatch")
        if any(value < 0 for value in (self.slippage, self.planned_loss, self.gap_stressed_loss)):
            raise ReportingError("nonnegative_cost_required")
        if self.gap_stressed_loss < self.planned_loss:
            raise ReportingError("gap_loss_below_planned_loss")
        has_fills = self.filled_quantity > 0
        if (self.fill_count > 0) != has_fills:
            raise ReportingError("fill_count_quantity_mismatch")
        if has_fills:
            if not isinstance(self.average_fill_price, Decimal):
                raise ReportingError("average_fill_price_required")
            if not self.average_fill_price.is_finite():
                raise ReportingError("finite_decimal_required")
            if self.average_fill_price <= 0:
                raise ReportingError("average_fill_price_required")
        elif self.average_fill_price is not None:
            raise ReportingError("average_fill_price_forbidden")
        if not _order_status_accepts_fill(
            self.order_status,
            order_quantity=self.order_quantity,
            filled_quantity=self.filled_quantity,
        ):
            raise ReportingError("order_status_fill_mismatch")


def render_trade_report(report: TradeReport) -> str:
    """Render one fixed-order Korean-first Telegram trade report."""
    if not isinstance(report, TradeReport):
        raise ReportingError("trade_report_required")
    average_price = (
        "N/A"
        if report.average_fill_price is None
        else canonical_decimal_text(report.average_fill_price)
    )
    fee_equivalent = (
        "N/A"
        if report.fee_usdt_equivalent is None
        else _decimal(report.fee_usdt_equivalent)
    )
    latency_state = "DELAYED" if report.latency_ms > _DELAY_THRESHOLD_MS else "ON_TIME"
    lines = ["[거래 보고]", *_context_lines(report.context)]
    lines.extend(
        (
            f"종목: {report.symbol}",
            "주문: "
            f"ref={report.order_reference}, 상태={report.order_status.value}, "
            f"방향={report.side.value}, 수량={_decimal(report.order_quantity)}",
            "체결: "
            f"건수={report.fill_count}, 수량={_decimal(report.filled_quantity)}, "
            f"평균가={average_price}",
            "수량 기준: "
            f"주문 venue={_decimal(report.order_venue_quantity)}, "
            f"주문 economic_base={_decimal(report.order_economic_base_quantity)}, "
            f"체결 venue={_decimal(report.filled_venue_quantity)}, "
            f"체결 economic_base={_decimal(report.filled_economic_base_quantity)}",
            f"비용: 수수료(USDT 환산)={fee_equivalent}, "
            f"불리한 슬리피지={_decimal(report.slippage)}",
            f"펀딩: {_decimal(report.funding)}",
            f"손익: 실현={_decimal(report.realized_pnl)}, 미실현={_decimal(report.unrealized_pnl)}",
            "손실: "
            f"계획={_decimal(report.planned_loss)}, "
            f"갭 스트레스={_decimal(report.gap_stressed_loss)}",
            f"건강: {report.health.value}",
            f"지연: {report.latency_ms}ms ({latency_state})",
            "경고: 계획 손실은 보장되지 않습니다 (planned loss not guaranteed).",
        )
    )
    if report.fee_breakdown or report.rebate_breakdown:
        lines.insert(
            -8,
            "비용 상세: "
            f"수수료={_render_currency_amounts(report.fee_breakdown)}, "
            f"리베이트={_render_currency_amounts(report.rebate_breakdown)}, "
            f"USDT 환산={fee_equivalent}",
        )
    return "\n".join(lines)


def trade_report_from_gate_result(
    *,
    context: ReportContext,
    symbol: str,
    side: OrderSide,
    result: GateOrderResult,
    reference_price: Decimal,
    planned_loss: Decimal,
    gap_stressed_loss: Decimal,
    funding: Decimal,
    realized_pnl: Decimal,
    unrealized_pnl: Decimal,
    latency_ms: int,
) -> TradeReport:
    """Map persisted Gate evidence to a report without inventing order state or fills."""
    if not isinstance(result, GateOrderResult):
        raise ReportingError("gate_order_result_required")
    _require_decimals(reference_price)
    if reference_price <= 0:
        raise ReportingError("positive_reference_price_required")
    fee_breakdown, rebate_breakdown, fee_usdt_equivalent = _gate_cost_summary(
        result,
        symbol=symbol,
    )
    return TradeReport(
        context=context,
        symbol=symbol,
        order_reference=result.result_hash,
        order_status=_status_from_gate_result(result),
        side=side,
        order_quantity=result.requested_economic_base_quantity,
        fill_count=len(result.fills),
        filled_quantity=result.cumulative_economic_base_fill,
        average_fill_price=result.average_fill_price,
        fee=(
            Decimal(0)
            if fee_usdt_equivalent is None
            else fee_usdt_equivalent
        ),
        slippage=_gate_adverse_slippage(
            result,
            side=side,
            reference_price=reference_price,
        ),
        planned_loss=planned_loss,
        gap_stressed_loss=gap_stressed_loss,
        funding=funding,
        realized_pnl=realized_pnl,
        unrealized_pnl=unrealized_pnl,
        health=_health_from_gate_result(result),
        latency_ms=latency_ms,
        order_venue_quantity=result.requested_venue_quantity,
        order_economic_base_quantity=result.requested_economic_base_quantity,
        filled_venue_quantity=result.cumulative_venue_fill,
        filled_economic_base_quantity=result.cumulative_economic_base_fill,
        fee_breakdown=fee_breakdown,
        rebate_breakdown=rebate_breakdown,
        fee_usdt_equivalent=fee_usdt_equivalent,
    )


def _decimal(value: Decimal) -> str:
    return canonical_decimal_text(value)


def _status_from_gate_result(result: GateOrderResult) -> OrderReportStatus:
    if result.cumulative_fill == result.requested_quantity:
        return OrderReportStatus.FILLED
    if result.cumulative_fill > 0:
        if result.venue_state in {
            GateVenueState.FAILED,
            VenueOrderState.CANCELLED,
            VenueOrderState.FAILED,
            VenueOrderState.LIQUIDATED,
            VenueOrderState.AUTO_DELEVERAGED,
        }:
            return OrderReportStatus.CANCELLED
        return OrderReportStatus.PARTIALLY_FILLED
    if result.disposition is GateOrderDisposition.REJECTED:
        return OrderReportStatus.FAILED
    if result.venue_state is VenueOrderState.SUBMISSION_UNKNOWN:
        return OrderReportStatus.UNKNOWN
    if result.venue_state is VenueOrderState.PERSISTED:
        return OrderReportStatus.PENDING
    if result.venue_state in {
        GateVenueState.SUBMITTED,
        GateVenueState.RECONCILED,
        GateVenueState.ORDER_OPEN,
        VenueOrderState.WORKING,
        VenueOrderState.PARTIALLY_FILLED,
    }:
        return OrderReportStatus.OPEN
    if result.venue_state is VenueOrderState.CANCELLED:
        return OrderReportStatus.CANCELLED
    return OrderReportStatus.FAILED


def _health_from_gate_result(result: GateOrderResult) -> ReportHealth:
    if result.venue_state is VenueOrderState.LIQUIDATED:
        return ReportHealth.CRITICAL_LIQUIDATION
    if result.venue_state is VenueOrderState.AUTO_DELEVERAGED:
        return ReportHealth.CRITICAL_ADL
    if result.disposition is GateOrderDisposition.REJECTED:
        return ReportHealth.CRITICAL
    if result.venue_state is VenueOrderState.SUBMISSION_UNKNOWN:
        return ReportHealth.DEGRADED
    if result.venue_state in {
        GateVenueState.HTTP_REJECTED,
        GateVenueState.SIGNING_REJECTED,
    }:
        return ReportHealth.CRITICAL
    if result.venue_state is GateVenueState.FAILED:
        return ReportHealth.DEGRADED if result.cumulative_fill > 0 else ReportHealth.CRITICAL
    return ReportHealth.HEALTHY


def _gate_cost_summary(
    result: GateOrderResult,
    *,
    symbol: str,
) -> tuple[
    tuple[CurrencyAmount, ...],
    tuple[CurrencyAmount, ...],
    Decimal | None,
]:
    _require_safe_symbol(symbol)
    base, quote = symbol.split("_", 1)
    if quote != "USDT":
        raise ReportingError("usdt_quote_required")
    fees: dict[str, Decimal] = {}
    rebates: dict[str, Decimal] = {}
    usdt_total = Decimal(0)
    conversion_complete = True
    fills = {fill.gate_trade_id: fill for fill in result.fills}
    for cost in result.costs:
        target = fees if cost.kind is GateCostKind.FEE else rebates
        target[cost.currency] = target.get(cost.currency, Decimal(0)) + cost.amount
        converted: Decimal | None
        if cost.currency == quote:
            converted = cost.amount
        elif cost.currency == base:
            parts = cost.source_ref.split(":")
            fill = (
                fills.get(parts[1])
                if len(parts) == 3
                and parts[0] == "fill"
                and parts[2] == "fee"
                else None
            )
            converted = None if fill is None else cost.amount * fill.price
        else:
            converted = None
        if converted is None:
            conversion_complete = False
        elif cost.kind is GateCostKind.FEE:
            usdt_total += converted
        else:
            usdt_total -= converted
    return (
        tuple(CurrencyAmount(currency, fees[currency]) for currency in sorted(fees)),
        tuple(
            CurrencyAmount(currency, rebates[currency])
            for currency in sorted(rebates)
        ),
        usdt_total if conversion_complete else None,
    )


def _gate_adverse_slippage(
    result: GateOrderResult,
    *,
    side: OrderSide,
    reference_price: Decimal,
) -> Decimal:
    total = Decimal(0)
    for fill in result.fills:
        difference = (
            fill.price - reference_price
            if side is OrderSide.BUY
            else reference_price - fill.price
        )
        total += (
            max(Decimal(0), difference)
            * fill.quantity
            * result.quanto_multiplier
        )
    return total


def _validate_currency_amounts(values: tuple[CurrencyAmount, ...]) -> None:
    if not isinstance(values, tuple) or not all(
        isinstance(value, CurrencyAmount) for value in values
    ):
        raise ReportingError("canonical_currency_breakdown_required")
    currencies = tuple(value.currency for value in values)
    if currencies != tuple(sorted(currencies)) or len(set(currencies)) != len(currencies):
        raise ReportingError("canonical_currency_breakdown_required")


def _render_currency_amounts(values: tuple[CurrencyAmount, ...]) -> str:
    if not values:
        return "없음"
    return ", ".join(
        f"{value.currency}={_decimal(value.amount)}"
        for value in values
    )


def _order_status_accepts_fill(
    status: OrderReportStatus,
    *,
    order_quantity: Decimal,
    filled_quantity: Decimal,
) -> bool:
    zero_fill = filled_quantity == 0
    partial_fill = Decimal(0) < filled_quantity < order_quantity
    full_fill = filled_quantity == order_quantity
    return {
        OrderReportStatus.PENDING: zero_fill,
        OrderReportStatus.OPEN: zero_fill,
        OrderReportStatus.PARTIALLY_FILLED: partial_fill,
        OrderReportStatus.FILLED: full_fill,
        OrderReportStatus.CANCELLED: zero_fill or partial_fill,
        OrderReportStatus.FAILED: zero_fill,
        OrderReportStatus.UNKNOWN: zero_fill or partial_fill,
    }.get(status, False)
