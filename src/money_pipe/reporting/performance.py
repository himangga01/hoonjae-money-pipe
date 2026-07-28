"""Exact daily, weekly, and monthly PnL/cost aggregation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc


class PerformanceReportError(SafeDomainError):
    """Performance evidence is non-UTC or numerically unsafe."""


@dataclass(frozen=True, slots=True)
class PerformanceEvent:
    occurred_at: datetime
    realized_pnl: Decimal
    unrealized_pnl_change: Decimal
    fees: Decimal
    funding: Decimal

    def __post_init__(self) -> None:
        try:
            ensure_utc(self.occurred_at)
        except TypeError, ValueError:
            raise PerformanceReportError("utc_performance_event_required") from None
        for value in (
            self.realized_pnl,
            self.unrealized_pnl_change,
            self.fees,
            self.funding,
        ):
            _finite(value)
        if self.fees < 0:
            raise PerformanceReportError("nonnegative_performance_fee_required")


@dataclass(frozen=True, slots=True)
class PeriodPerformance:
    period: str
    started_at: datetime
    ended_at: datetime
    realized_pnl: Decimal
    unrealized_pnl_change: Decimal
    fees: Decimal
    funding: Decimal
    net_pnl: Decimal


@dataclass(frozen=True, slots=True)
class PerformanceReports:
    daily: PeriodPerformance
    weekly: PeriodPerformance
    monthly: PeriodPerformance


def build_performance_reports(
    events: tuple[PerformanceEvent, ...],
    *,
    as_of: datetime,
) -> PerformanceReports:
    """Aggregate UTC calendar windows using Decimal only."""
    current = ensure_utc(as_of)
    if not isinstance(events, tuple) or not all(
        isinstance(event, PerformanceEvent) for event in events
    ):
        raise PerformanceReportError("canonical_performance_events_required")
    day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = day_start - timedelta(days=day_start.weekday())
    month_start = day_start.replace(day=1)
    return PerformanceReports(
        daily=_aggregate("DAILY", events, day_start, current),
        weekly=_aggregate("WEEKLY", events, week_start, current),
        monthly=_aggregate("MONTHLY", events, month_start, current),
    )


def render_performance_report(reports: PerformanceReports) -> str:
    if not isinstance(reports, PerformanceReports):
        raise PerformanceReportError("performance_reports_required")
    return "\n".join(
        (
            "성과 요약 (UTC)",
            _period_line(reports.daily),
            _period_line(reports.weekly),
            _period_line(reports.monthly),
        )
    )


def _aggregate(
    period: str,
    events: tuple[PerformanceEvent, ...],
    start: datetime,
    end: datetime,
) -> PeriodPerformance:
    selected = tuple(event for event in events if start <= event.occurred_at <= end)
    realized = sum((event.realized_pnl for event in selected), Decimal(0))
    unrealized = sum(
        (event.unrealized_pnl_change for event in selected),
        Decimal(0),
    )
    fees = sum((event.fees for event in selected), Decimal(0))
    funding = sum((event.funding for event in selected), Decimal(0))
    return PeriodPerformance(
        period=period,
        started_at=start.astimezone(UTC),
        ended_at=end.astimezone(UTC),
        realized_pnl=realized,
        unrealized_pnl_change=unrealized,
        fees=fees,
        funding=funding,
        net_pnl=realized + unrealized - fees + funding,
    )


def _period_line(report: PeriodPerformance) -> str:
    return (
        f"{report.period}: 순손익 {report.net_pnl}, 실현 {report.realized_pnl}, "
        f"미실현변화 {report.unrealized_pnl_change}, 수수료 {report.fees}, "
        f"펀딩 {report.funding}"
    )


def _finite(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise PerformanceReportError("finite_performance_decimal_required")


__all__ = [
    "PerformanceEvent",
    "PerformanceReportError",
    "PerformanceReports",
    "PeriodPerformance",
    "build_performance_reports",
    "render_performance_report",
]
