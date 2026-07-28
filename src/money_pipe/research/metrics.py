"""Cost-complete Decimal performance metrics for frozen score segments."""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from money_pipe.research.manifest import ManifestError

_ZERO = Decimal(0)
_ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class PerformanceMetrics:
    """Normative Decimal metrics retained by a research scorecard."""

    cagr: Decimal | None
    max_drawdown: Decimal | None
    calmar: Decimal | None
    profit_factor: Decimal | None
    sharpe: Decimal | None
    net_return: Decimal | None


def geometric_net_return(returns: tuple[Decimal, ...]) -> Decimal | None:
    """Compound exact dimensionless returns in chronological order."""
    values = _validated_returns(returns)
    if not values:
        return None
    with localcontext() as context:
        context.prec = max(context.prec, 50)
        wealth = _ONE
        for value in values:
            wealth *= _ONE + value
        return wealth - _ONE


def cagr(
    returns: tuple[Decimal, ...],
    *,
    scored_calendar_days: Decimal,
) -> Decimal | None:
    """Compute CAGR from manifest duration, never from row count."""
    if (
        not isinstance(scored_calendar_days, Decimal)
        or not scored_calendar_days.is_finite()
        or scored_calendar_days <= 0
    ):
        raise ManifestError("positive_scored_calendar_days_required")
    values = _validated_returns(returns)
    if not values:
        return None
    with localcontext() as context:
        context.prec = max(context.prec, 50)
        wealth = _ONE
        for value in values:
            wealth *= _ONE + value
        if wealth <= 0:
            return None
        exponent = Decimal("365.2425") / scored_calendar_days
        return context.power(wealth, exponent) - _ONE


def max_drawdown(returns: tuple[Decimal, ...]) -> Decimal | None:
    """Maximum peak-to-trough ratio over a chained mark-to-market curve."""
    values = _validated_returns(returns)
    if not values:
        return None
    wealth = _ONE
    peak = _ONE
    maximum = _ZERO
    with localcontext() as context:
        context.prec = max(context.prec, 50)
        for value in values:
            wealth *= _ONE + value
            if wealth <= 0:
                return _ONE
            peak = max(peak, wealth)
            maximum = max(maximum, (peak - wealth) / peak)
    return maximum


def max_drawdown_from_equity(equity_points: tuple[Decimal, ...]) -> Decimal | None:
    """Compute MDD from every supplied bar-close/execution-event equity point."""
    if not isinstance(equity_points, tuple):
        raise ManifestError("equity_points_required")
    if not equity_points:
        return None
    for value in equity_points:
        _finite(value)
        if value <= 0:
            raise ManifestError("positive_equity_point_required")
    peak = equity_points[0]
    maximum = _ZERO
    for value in equity_points:
        peak = max(peak, value)
        maximum = max(maximum, (peak - value) / peak)
    return maximum


def calmar_ratio(cagr_value: Decimal | None, drawdown: Decimal | None) -> Decimal | None:
    """Return raw Calmar; the score layer alone applies the MDD=0 cap."""
    if cagr_value is None or drawdown is None:
        return None
    _finite(cagr_value)
    _finite(drawdown)
    if drawdown < 0:
        raise ManifestError("nonnegative_drawdown_required")
    if drawdown == 0:
        return Decimal("Infinity") if cagr_value > 0 else _ZERO
    return cagr_value / drawdown


def profit_factor(trade_pnls: tuple[Decimal, ...]) -> Decimal:
    """Positive completed-intent PnL divided by absolute negative PnL."""
    if not isinstance(trade_pnls, tuple):
        raise ManifestError("trade_pnls_required")
    for value in trade_pnls:
        _finite(value)
    if not trade_pnls:
        return _ZERO
    gains = sum((value for value in trade_pnls if value > 0), start=_ZERO)
    losses = -sum((value for value in trade_pnls if value < 0), start=_ZERO)
    if losses == 0:
        return Decimal("Infinity") if gains > 0 else _ZERO
    return gains / losses


def nonannualized_sharpe(returns: tuple[Decimal, ...]) -> Decimal | None:
    """Daily Sharpe with zero risk-free rate and sample standard deviation."""
    values = _validated_returns(returns)
    if len(values) < 2:
        return None
    mean, variance = _sample_mean_variance(values)
    if variance == 0:
        if mean > 0:
            return Decimal("Infinity")
        if mean < 0:
            return Decimal("-Infinity")
        return _ZERO
    return mean / variance.sqrt()


def annualized_sharpe(returns: tuple[Decimal, ...]) -> Decimal | None:
    """Hard-gate Sharpe annualized with sqrt(365)."""
    daily = nonannualized_sharpe(returns)
    if daily is None or not daily.is_finite():
        return daily
    with localcontext() as context:
        context.prec = max(context.prec, 50)
        return daily * Decimal(365).sqrt()


def compute_performance_metrics(
    *,
    daily_returns: tuple[Decimal, ...],
    completed_trade_pnls: tuple[Decimal, ...],
    scored_calendar_days: Decimal,
    equity_points: tuple[Decimal, ...] | None = None,
) -> PerformanceMetrics:
    """Assemble the exact metric set bound into SCORE_V1."""
    growth = cagr(daily_returns, scored_calendar_days=scored_calendar_days)
    drawdown = (
        max_drawdown(daily_returns)
        if equity_points is None
        else max_drawdown_from_equity(equity_points)
    )
    return PerformanceMetrics(
        cagr=growth,
        max_drawdown=drawdown,
        calmar=calmar_ratio(growth, drawdown),
        profit_factor=profit_factor(completed_trade_pnls),
        sharpe=annualized_sharpe(daily_returns),
        net_return=geometric_net_return(daily_returns),
    )


def _sample_mean_variance(values: tuple[Decimal, ...]) -> tuple[Decimal, Decimal]:
    with localcontext() as context:
        context.prec = max(context.prec, 50)
        count = Decimal(len(values))
        mean = sum(values, start=_ZERO) / count
        variance = sum(((value - mean) ** 2 for value in values), start=_ZERO) / (
            count - _ONE
        )
        return mean, variance


def _validated_returns(returns: tuple[Decimal, ...]) -> tuple[Decimal, ...]:
    if not isinstance(returns, tuple):
        raise ManifestError("daily_returns_required")
    for value in returns:
        _finite(value)
        if value <= -1:
            raise ManifestError("return_below_total_loss")
    return returns


def _finite(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ManifestError("finite_decimal_required")

