"""Secret-safe Telegram status reporting for account, execution, and risk state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from money_pipe.audit.redaction import redact_and_hash
from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType, OrderSide
from money_pipe.domain.errors import SafeDomainError


class StatusReportError(SafeDomainError):
    """A status projection contains unsafe or inconsistent values."""


@dataclass(frozen=True, slots=True)
class BalanceStatus:
    currency: str
    total: Decimal
    available: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.currency, str) or not self.currency:
            raise StatusReportError("balance_currency_required")
        _nonnegative(self.total)
        _nonnegative(self.available)
        if self.available > self.total:
            raise StatusReportError("available_balance_exceeds_total")


@dataclass(frozen=True, slots=True)
class OrderStatus:
    order_ref: str
    symbol: str
    side: OrderSide
    state: str
    quantity: Decimal
    filled_quantity: Decimal
    protective: bool

    def __post_init__(self) -> None:
        if (
            not isinstance(self.order_ref, str)
            or not self.order_ref
            or not isinstance(self.symbol, str)
            or not self.symbol
            or not isinstance(self.side, OrderSide)
            or not isinstance(self.state, str)
            or not self.state
            or not isinstance(self.protective, bool)
        ):
            raise StatusReportError("canonical_order_status_required")
        _nonnegative(self.quantity)
        _nonnegative(self.filled_quantity)
        if self.filled_quantity > self.quantity:
            raise StatusReportError("order_fill_exceeds_quantity")


@dataclass(frozen=True, slots=True)
class PositionStatus:
    symbol: str
    signed_quantity: Decimal
    leverage: Decimal | None
    average_entry: Decimal
    mark_price: Decimal
    unrealized_pnl: Decimal
    liquidation: bool
    adl: bool

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol:
            raise StatusReportError("position_symbol_required")
        _finite(self.signed_quantity)
        _positive(self.average_entry)
        _positive(self.mark_price)
        _finite(self.unrealized_pnl)
        if self.leverage is not None:
            _positive(self.leverage)
        if not isinstance(self.liquidation, bool) or not isinstance(self.adl, bool):
            raise StatusReportError("boolean_position_incident_required")


@dataclass(frozen=True, slots=True)
class HealthStatus:
    live_locked: bool
    execution_state: str
    data_age: timedelta
    clock_skew: timedelta
    mismatch_age: timedelta | None
    event_watermark: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.live_locked, bool)
            or not isinstance(self.execution_state, str)
            or not self.execution_state
            or not is_canonical_sha256_reference(self.event_watermark)
        ):
            raise StatusReportError("canonical_health_status_required")
        for value in (self.data_age, self.clock_skew, self.mismatch_age):
            if value is not None and (
                not isinstance(value, timedelta) or value < timedelta(0)
            ):
                raise StatusReportError("nonnegative_health_duration_required")


@dataclass(frozen=True, slots=True)
class StatusSnapshot:
    environment: str
    mode: str
    market: MarketType
    masked_subaccount: str
    balances: tuple[BalanceStatus, ...]
    orders: tuple[OrderStatus, ...]
    positions: tuple[PositionStatus, ...]
    realized_pnl: Decimal
    fees: Decimal
    funding: Decimal
    risk_summary: str
    health: HealthStatus
    next_actions: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            self.environment not in {"TESTNET", "LIVE"}
            or self.mode not in {"MANUAL", "AUTOMATED"}
            or not isinstance(self.market, MarketType)
            or not isinstance(self.masked_subaccount, str)
            or "***" not in self.masked_subaccount
            or not isinstance(self.risk_summary, str)
            or not self.risk_summary
            or not isinstance(self.health, HealthStatus)
        ):
            raise StatusReportError("canonical_status_snapshot_required")
        if (
            not all(isinstance(row, BalanceStatus) for row in self.balances)
            or not all(isinstance(row, OrderStatus) for row in self.orders)
            or not all(isinstance(row, PositionStatus) for row in self.positions)
            or not all(isinstance(value, str) and value for value in self.next_actions)
        ):
            raise StatusReportError("canonical_status_collections_required")
        for value in (self.risk_summary, *self.next_actions):
            if redact_and_hash(value).redacted_canonical_text != value:
                raise StatusReportError("secret_safe_status_text_required")
        _finite(self.realized_pnl)
        _nonnegative(self.fees)
        _finite(self.funding)


def render_status_report(snapshot: StatusSnapshot) -> str:
    """Render a Korean Telegram summary without raw identities or external payloads."""
    if not isinstance(snapshot, StatusSnapshot):
        raise StatusReportError("status_snapshot_required")
    critical = tuple(
        position.symbol
        for position in snapshot.positions
        if position.liquidation or position.adl
    )
    lines = [
        f"환경: {snapshot.environment}",
        f"모드/시장: {snapshot.mode}/{snapshot.market.value}",
        f"계정: {snapshot.masked_subaccount}",
        (
            "실거래 잠금: 잠김"
            if snapshot.health.live_locked
            else "실거래 잠금: 해제 상태"
        ),
        f"실행 상태: {snapshot.health.execution_state}",
        f"위험: {snapshot.risk_summary}",
        "잔고:",
    ]
    lines.extend(
        f"- {row.currency}: 총 {row.total}, 가용 {row.available}"
        for row in snapshot.balances
    )
    lines.append("주문:")
    lines.extend(
        (
            f"- {row.order_ref} {row.symbol} {row.side.value} {row.state} "
            f"{row.filled_quantity}/{row.quantity}"
            + (" [보호]" if row.protective else "")
        )
        for row in snapshot.orders
    )
    lines.append("포지션:")
    lines.extend(
        (
            f"- {row.symbol}: 수량 {row.signed_quantity}, 평균 {row.average_entry}, "
            f"mark {row.mark_price}, 미실현 {row.unrealized_pnl}"
        )
        for row in snapshot.positions
    )
    lines.append(
        f"손익/비용: 실현 {snapshot.realized_pnl}, 수수료 {snapshot.fees}, "
        f"펀딩 {snapshot.funding}"
    )
    lines.append(
        f"건강: data {snapshot.health.data_age.total_seconds():g}s, "
        f"clock {snapshot.health.clock_skew.total_seconds():g}s"
    )
    if snapshot.health.mismatch_age is not None:
        lines.append(
            f"불일치 지속: {snapshot.health.mismatch_age.total_seconds():g}s"
        )
    if critical:
        lines.append("최상위 위험 사건(강제청산/ADL): " + ", ".join(critical))
    lines.append("다음 동작: " + ", ".join(snapshot.next_actions))
    return "\n".join(lines)


def _finite(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise StatusReportError("finite_status_decimal_required")


def _nonnegative(value: Decimal) -> None:
    _finite(value)
    if value < 0:
        raise StatusReportError("nonnegative_status_decimal_required")


def _positive(value: Decimal) -> None:
    _finite(value)
    if value <= 0:
        raise StatusReportError("positive_status_decimal_required")


__all__ = [
    "BalanceStatus",
    "HealthStatus",
    "OrderStatus",
    "PositionStatus",
    "StatusReportError",
    "StatusSnapshot",
    "render_status_report",
]
