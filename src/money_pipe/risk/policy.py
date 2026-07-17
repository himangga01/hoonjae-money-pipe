"""Immutable MANUAL_V1 hard-limit policy."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from money_pipe.domain.enums import MarketType, PositionDirection


class RiskCode(StrEnum):
    """Closed MANUAL_V1 rejection reasons."""

    INVALID_REQUEST = "INVALID_REQUEST"
    PLANNED_LOSS_LIMIT = "PLANNED_LOSS_LIMIT"
    AGGREGATE_RISK_LIMIT = "AGGREGATE_RISK_LIMIT"
    SPOT_BUDGET_LIMIT = "SPOT_BUDGET_LIMIT"
    FUTURES_MARGIN_LIMIT = "FUTURES_MARGIN_LIMIT"
    FUTURES_NOTIONAL_LIMIT = "FUTURES_NOTIONAL_LIMIT"
    LEVERAGE_LIMIT = "LEVERAGE_LIMIT"
    CONCURRENT_INTENT_LIMIT = "CONCURRENT_INTENT_LIMIT"
    AUTHORITY_MISMATCH = "AUTHORITY_MISMATCH"
    MARK_PRICE_TRIGGER_REQUIRED = "MARK_PRICE_TRIGGER_REQUIRED"
    LIQUIDATION_BUFFER = "LIQUIDATION_BUFFER"


@dataclass(frozen=True, slots=True)
class RiskRequest:
    """Worst-case exposure requested by one preview."""

    symbol: str
    base_asset: str
    market: MarketType
    direction: PositionDirection
    equity: Decimal
    planned_loss: Decimal
    spot_budget: Decimal
    futures_margin: Decimal
    futures_notional: Decimal
    leverage: Decimal
    gap_stressed_loss: Decimal
    stop_price: Decimal
    liquidation_price: Decimal | None
    liquidation_buffer: Decimal
    trigger_basis: str | None


@dataclass(frozen=True, slots=True)
class RiskSnapshot:
    """Authoritative account-wide utilization before this request."""

    aggregate_open_risk: Decimal
    spot_budget: Decimal
    futures_margin: Decimal
    futures_notional: Decimal
    manual_intents: int
    external_or_orphaned: bool


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """Decision plus exact utilization and remaining amounts."""

    allowed: bool
    codes: tuple[RiskCode, ...]
    utilization: dict[str, Decimal]
    remaining: dict[str, Decimal]


class ManualRiskPolicy:
    """MANUAL_V1 fixed limits; confirmations cannot alter these values."""

    planned_loss_ratio = Decimal("0.005")
    aggregate_risk_ratio = Decimal("0.02")
    spot_budget_ratio = Decimal("0.10")
    futures_margin_ratio = Decimal("0.05")
    futures_notional_ratio = Decimal("0.20")
    max_leverage = Decimal(5)
    max_manual_intents = 3

    def evaluate(self, request: RiskRequest, snapshot: RiskSnapshot) -> RiskDecision:
        """Evaluate current plus requested exposure without clamping any value."""
        codes: list[RiskCode] = []
        numeric = (
            request.equity,
            request.planned_loss,
            request.spot_budget,
            request.futures_margin,
            request.futures_notional,
            request.leverage,
            request.gap_stressed_loss,
            request.stop_price,
            request.liquidation_buffer,
            snapshot.aggregate_open_risk,
            snapshot.spot_budget,
            snapshot.futures_margin,
            snapshot.futures_notional,
        )
        if (
            request.equity <= 0
            or any(not value.is_finite() or value < 0 for value in numeric)
            or snapshot.manual_intents < 0
        ):
            codes.append(RiskCode.INVALID_REQUEST)

        worst_loss = max(request.planned_loss, request.gap_stressed_loss)
        limits = {
            "planned_loss": request.equity * self.planned_loss_ratio,
            "aggregate_open_risk": request.equity * self.aggregate_risk_ratio,
            "spot_budget": request.equity * self.spot_budget_ratio,
            "futures_margin": request.equity * self.futures_margin_ratio,
            "futures_notional": request.equity * self.futures_notional_ratio,
        }
        used = {
            "planned_loss": worst_loss,
            "aggregate_open_risk": snapshot.aggregate_open_risk + worst_loss,
            "spot_budget": snapshot.spot_budget + request.spot_budget,
            "futures_margin": snapshot.futures_margin + request.futures_margin,
            "futures_notional": snapshot.futures_notional + request.futures_notional,
        }
        checks = (
            ("planned_loss", RiskCode.PLANNED_LOSS_LIMIT),
            ("aggregate_open_risk", RiskCode.AGGREGATE_RISK_LIMIT),
            ("spot_budget", RiskCode.SPOT_BUDGET_LIMIT),
            ("futures_margin", RiskCode.FUTURES_MARGIN_LIMIT),
            ("futures_notional", RiskCode.FUTURES_NOTIONAL_LIMIT),
        )
        for field, code in checks:
            if used[field] > limits[field]:
                codes.append(code)
        if request.leverage > self.max_leverage:
            codes.append(RiskCode.LEVERAGE_LIMIT)
        if snapshot.manual_intents + 1 > self.max_manual_intents:
            codes.append(RiskCode.CONCURRENT_INTENT_LIMIT)
        if snapshot.external_or_orphaned:
            codes.append(RiskCode.AUTHORITY_MISMATCH)
        if request.market is MarketType.PERPETUAL:
            if request.trigger_basis != "MARK_PRICE":
                codes.append(RiskCode.MARK_PRICE_TRIGGER_REQUIRED)
            if not _stop_precedes_liquidation(request):
                codes.append(RiskCode.LIQUIDATION_BUFFER)

        utilization = {field: used[field] / request.equity for field in used}
        remaining = {field: limits[field] - used[field] for field in used}
        return RiskDecision(not codes, tuple(dict.fromkeys(codes)), utilization, remaining)


def _stop_precedes_liquidation(request: RiskRequest) -> bool:
    if request.liquidation_price is None or request.liquidation_price <= 0:
        return False
    if request.direction is PositionDirection.LONG:
        boundary = request.liquidation_price * (Decimal(1) + request.liquidation_buffer)
        return request.stop_price > boundary
    boundary = request.liquidation_price * (Decimal(1) - request.liquidation_buffer)
    return request.stop_price < boundary
