"""Incident halt and ROLLING_SCORE_V1 demotion policy."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from money_pipe.domain.values import ensure_utc


class PromotionIncident(StrEnum):
    """Every SR-005 event that immediately blocks new exposure."""

    DAILY_LOSS = "daily_loss"
    LIVE_DRAWDOWN = "live_drawdown"
    STALE_ACTIVE_STATE = "stale_active_state"
    CLOCK_SKEW = "clock_skew"
    UNRESOLVED_ORDER_OR_ACCOUNT_MISMATCH = "unresolved_order_or_account_mismatch"
    SUSPECTED_DUPLICATE_ORDER = "suspected_duplicate_order"
    SUSPECTED_SECRET_EXPOSURE = "suspected_secret_exposure"
    STOP_LOSS_FAILURE = "stop_loss_failure"
    FORCED_LIQUIDATION = "forced_liquidation"
    AUTO_DELEVERAGING = "auto_deleveraging"


class DemotionAction(StrEnum):
    """Operational action selected by the evaluator."""

    KEEP = "KEEP"
    HALT = "HALT"
    DEMOTE = "DEMOTE"


@dataclass(frozen=True, slots=True)
class RollingPerformanceEvidence:
    """Frozen observation-window metrics for ROLLING_SCORE_V1."""

    live_started_at: datetime
    evaluated_at: datetime
    observation_days: int
    completed_trades: int
    net_return: Decimal
    profit_factor: Decimal
    rolling_score: Decimal
    score_formula_version: str

    def __post_init__(self) -> None:
        ensure_utc(self.live_started_at)
        ensure_utc(self.evaluated_at)
        if self.evaluated_at < self.live_started_at:
            raise ValueError("evaluation_precedes_live_start")
        for value in (self.observation_days, self.completed_trades):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("nonnegative_integer_required")
        for value in (self.net_return, self.profit_factor, self.rolling_score):
            if not isinstance(value, Decimal) or not value.is_finite():
                raise ValueError("finite_decimal_required")


@dataclass(frozen=True, slots=True)
class DemotionDecision:
    """Fail-closed halt/demotion decision with one stable reason."""

    action: DemotionAction
    reason: str | None


class DemotionEvaluator:
    """Apply immediate SR-005 halts before periodic performance demotion."""

    def evaluate(
        self,
        evidence: RollingPerformanceEvidence,
        *,
        incidents: frozenset[PromotionIncident] = frozenset(),
    ) -> DemotionDecision:
        if incidents:
            incident = sorted(incidents, key=lambda item: item.value)[0]
            return DemotionDecision(DemotionAction.HALT, f"sr005:{incident.value}")
        if evidence.score_formula_version != "ROLLING_SCORE_V1":
            return DemotionDecision(DemotionAction.DEMOTE, "rolling_score_formula_mismatch")

        live_age = evidence.evaluated_at - evidence.live_started_at
        if live_age >= timedelta(days=90) and evidence.completed_trades < 30:
            return DemotionDecision(
                DemotionAction.DEMOTE,
                "insufficient_90_day_evidence",
            )

        if evidence.rolling_score < Decimal("70"):
            return DemotionDecision(DemotionAction.DEMOTE, "rolling_score_below_70")
        if evidence.net_return <= 0 and evidence.profit_factor < Decimal("1.0"):
            return DemotionDecision(
                DemotionAction.DEMOTE,
                "rolling_performance_failed",
            )
        return DemotionDecision(DemotionAction.KEEP, None)
