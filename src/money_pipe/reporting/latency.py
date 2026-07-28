"""Secret-free latency status rendering for Telegram reports."""

from dataclasses import dataclass
from enum import StrEnum

from money_pipe.observability.metrics import LatencyMetric, MetricError


class DeliveryState(StrEnum):
    """Closed delivery states exposed to operators."""

    ON_TIME = "ON_TIME"
    DELAYED = "DELAYED"


@dataclass(frozen=True, slots=True)
class LatencyStatus:
    """One low-cardinality latency result with a safe Korean status line."""

    metric: LatencyMetric
    latency_ms: int
    target_ms: int
    state: DeliveryState
    safe_text: str


def render_latency_status(
    *,
    metric: LatencyMetric,
    latency_ms: int,
    target_ms: int,
) -> LatencyStatus:
    """Label a target breach without including user, signal, or order identifiers."""
    if not isinstance(metric, LatencyMetric):
        raise MetricError("latency_metric_required")
    for value in (latency_ms, target_ms):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise MetricError("nonnegative_latency_ms_required")
    if target_ms == 0:
        raise MetricError("positive_latency_target_required")
    state = DeliveryState.ON_TIME if latency_ms <= target_ms else DeliveryState.DELAYED
    label = {
        LatencyMetric.INPUT_TO_CONFIRMATION: "입력→확인",
        LatencyMetric.RECOVERY_MISMATCH_DETECTION: "복구 불일치 탐지",
        LatencyMetric.TELEGRAM_EVENT_REFLECTION: "Telegram 상태 반영",
    }[metric]
    suffix = "" if state is DeliveryState.ON_TIME else " 지연"
    return LatencyStatus(
        metric=metric,
        latency_ms=latency_ms,
        target_ms=target_ms,
        state=state,
        safe_text=f"{label}{suffix}: {latency_ms}ms (목표 {target_ms}ms)",
    )
