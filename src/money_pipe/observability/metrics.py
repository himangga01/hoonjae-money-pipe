"""Low-cardinality deterministic latency metrics for service-level evidence."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from statistics import median

from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc


class MetricError(SafeDomainError):
    """A latency observation or service-level population is invalid."""


class LatencyMetric(StrEnum):
    """Closed metric names; arbitrary user/order labels are intentionally absent."""

    INPUT_TO_CONFIRMATION = "input_to_confirmation"
    RECOVERY_MISMATCH_DETECTION = "recovery_mismatch_detection"
    TELEGRAM_EVENT_REFLECTION = "telegram_event_reflection"


@dataclass(frozen=True, slots=True)
class ServiceLevelTargets:
    """Versioned thresholds from SC-003, SC-005, and SC-006."""

    input_confirmation_median_ms: int
    recovery_mismatch_max_ms: int
    telegram_reflection_target_ms: int
    telegram_required_ratio: float

    @classmethod
    def specification_v1(cls) -> "ServiceLevelTargets":
        return cls(
            input_confirmation_median_ms=60_000,
            recovery_mismatch_max_ms=120_000,
            telegram_reflection_target_ms=5_000,
            telegram_required_ratio=0.95,
        )


@dataclass(frozen=True, slots=True)
class ServiceLevelEvaluation:
    """Deterministic aggregate evidence over one explicit sample population."""

    input_confirmation_median_ms: int
    recovery_mismatch_max_ms: int
    telegram_within_target_ratio: float
    input_confirmation_passed: bool
    recovery_mismatch_passed: bool
    telegram_reflection_passed: bool

    @property
    def passed(self) -> bool:
        return (
            self.input_confirmation_passed
            and self.recovery_mismatch_passed
            and self.telegram_reflection_passed
        )


class LatencyMetrics:
    """In-memory deterministic collector with only three closed metric series."""

    __slots__ = ("_observations",)

    def __init__(self) -> None:
        self._observations: dict[LatencyMetric, list[int]] = {
            metric: [] for metric in LatencyMetric
        }

    def observe_interval(
        self,
        metric: LatencyMetric,
        *,
        started_at: datetime,
        completed_at: datetime,
    ) -> None:
        """Record an exact UTC interval without accepting cardinality labels."""
        try:
            started = ensure_utc(started_at)
            completed = ensure_utc(completed_at)
        except (TypeError, ValueError):
            raise MetricError("utc_metric_timestamp_required") from None
        delta = completed - started
        if delta.total_seconds() < 0:
            raise MetricError("completed_before_started")
        milliseconds = (
            delta.days * 86_400_000
            + delta.seconds * 1_000
            + delta.microseconds // 1_000
        )
        self.observe_ms(metric, milliseconds)

    def observe_ms(self, metric: LatencyMetric, latency_ms: int) -> None:
        if not isinstance(metric, LatencyMetric):
            raise MetricError("latency_metric_required")
        if (
            isinstance(latency_ms, bool)
            or not isinstance(latency_ms, int)
            or latency_ms < 0
        ):
            raise MetricError("nonnegative_latency_ms_required")
        self._observations[metric].append(latency_ms)

    def snapshot(self, metric: LatencyMetric) -> tuple[int, ...]:
        if not isinstance(metric, LatencyMetric):
            raise MetricError("latency_metric_required")
        return tuple(self._observations[metric])

    def evaluate(self, targets: ServiceLevelTargets) -> ServiceLevelEvaluation:
        """Evaluate complete explicit populations against specification targets."""
        _require_targets(targets)
        if any(not values for values in self._observations.values()):
            raise MetricError("complete_service_level_sample_required")
        input_values = self._observations[LatencyMetric.INPUT_TO_CONFIRMATION]
        recovery_values = self._observations[LatencyMetric.RECOVERY_MISMATCH_DETECTION]
        telegram_values = self._observations[LatencyMetric.TELEGRAM_EVENT_REFLECTION]
        median_value = median(input_values)
        input_median = (
            int(median_value)
            if isinstance(median_value, int) or median_value.is_integer()
            else _round_half_up(median_value)
        )
        recovery_max = max(recovery_values)
        on_time = sum(
            value <= targets.telegram_reflection_target_ms for value in telegram_values
        )
        telegram_ratio = on_time / len(telegram_values)
        return ServiceLevelEvaluation(
            input_confirmation_median_ms=input_median,
            recovery_mismatch_max_ms=recovery_max,
            telegram_within_target_ratio=telegram_ratio,
            input_confirmation_passed=(
                input_median <= targets.input_confirmation_median_ms
            ),
            recovery_mismatch_passed=(
                recovery_max <= targets.recovery_mismatch_max_ms
            ),
            telegram_reflection_passed=(
                telegram_ratio >= targets.telegram_required_ratio
            ),
        )


def _require_targets(targets: ServiceLevelTargets) -> None:
    if not isinstance(targets, ServiceLevelTargets):
        raise MetricError("service_level_targets_required")
    integers = (
        targets.input_confirmation_median_ms,
        targets.recovery_mismatch_max_ms,
        targets.telegram_reflection_target_ms,
    )
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in integers):
        raise MetricError("positive_service_level_target_required")
    if (
        not isinstance(targets.telegram_required_ratio, float)
        or not 0 < targets.telegram_required_ratio <= 1
    ):
        raise MetricError("telegram_ratio_target_required")


def _round_half_up(value: float) -> int:
    return int(value + 0.5)
