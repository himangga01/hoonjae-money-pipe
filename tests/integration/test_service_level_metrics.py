"""Deterministic service-level metrics and delayed-report journey."""

from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.observability.metrics import (
    LatencyMetric,
    LatencyMetrics,
    MetricError,
    ServiceLevelTargets,
)
from money_pipe.reporting.latency import DeliveryState, render_latency_status

START = datetime(2026, 7, 29, 0, 0, tzinfo=UTC)


def _observe_seconds(
    metrics: LatencyMetrics,
    metric: LatencyMetric,
    seconds: int,
    *,
    offset: int,
) -> None:
    started_at = START + timedelta(minutes=offset)
    metrics.observe_interval(
        metric,
        started_at=started_at,
        completed_at=started_at + timedelta(seconds=seconds),
    )


@pytest.mark.integration
def test_service_level_targets_pass_for_deterministic_boundary_samples() -> None:
    metrics = LatencyMetrics()
    for offset, seconds in enumerate((20, 40, 60, 60, 80)):
        _observe_seconds(
            metrics,
            LatencyMetric.INPUT_TO_CONFIRMATION,
            seconds,
            offset=offset,
        )
    for offset, seconds in enumerate((30, 60, 90, 120), start=10):
        _observe_seconds(
            metrics,
            LatencyMetric.RECOVERY_MISMATCH_DETECTION,
            seconds,
            offset=offset,
        )
    for offset in range(100):
        _observe_seconds(
            metrics,
            LatencyMetric.TELEGRAM_EVENT_REFLECTION,
            5 if offset < 95 else 6,
            offset=offset + 20,
        )

    evaluation = metrics.evaluate(ServiceLevelTargets.specification_v1())

    assert evaluation.input_confirmation_median_ms == 60_000
    assert evaluation.recovery_mismatch_max_ms == 120_000
    assert evaluation.telegram_within_target_ratio == 0.95
    assert evaluation.input_confirmation_passed is True
    assert evaluation.recovery_mismatch_passed is True
    assert evaluation.telegram_reflection_passed is True
    assert evaluation.passed is True


@pytest.mark.integration
def test_delayed_event_is_labeled_and_failed_sample_never_claims_pass() -> None:
    metrics = LatencyMetrics()
    _observe_seconds(metrics, LatencyMetric.INPUT_TO_CONFIRMATION, 61, offset=0)
    _observe_seconds(metrics, LatencyMetric.RECOVERY_MISMATCH_DETECTION, 121, offset=1)
    _observe_seconds(metrics, LatencyMetric.TELEGRAM_EVENT_REFLECTION, 6, offset=2)

    evaluation = metrics.evaluate(ServiceLevelTargets.specification_v1())
    report = render_latency_status(
        metric=LatencyMetric.TELEGRAM_EVENT_REFLECTION,
        latency_ms=6_000,
        target_ms=5_000,
    )

    assert evaluation.passed is False
    assert evaluation.input_confirmation_passed is False
    assert evaluation.recovery_mismatch_passed is False
    assert evaluation.telegram_reflection_passed is False
    assert report.state is DeliveryState.DELAYED
    assert report.safe_text == "Telegram 상태 반영 지연: 6000ms (목표 5000ms)"


@pytest.mark.integration
def test_latency_metrics_reject_negative_naive_and_high_cardinality_labels() -> None:
    metrics = LatencyMetrics()

    with pytest.raises(MetricError, match="completed_before_started"):
        metrics.observe_interval(
            LatencyMetric.INPUT_TO_CONFIRMATION,
            started_at=START,
            completed_at=START - timedelta(microseconds=1),
        )
    with pytest.raises(MetricError, match="utc_metric_timestamp_required"):
        metrics.observe_interval(
            LatencyMetric.INPUT_TO_CONFIRMATION,
            started_at=START.replace(tzinfo=None),
            completed_at=START,
        )
    with pytest.raises(MetricError, match="latency_metric_required"):
        metrics.observe_ms("intent-123", 1)  # type: ignore[arg-type]

    assert not hasattr(metrics, "labels")


@pytest.mark.integration
def test_evaluation_requires_all_three_metric_populations() -> None:
    metrics = LatencyMetrics()
    metrics.observe_ms(LatencyMetric.INPUT_TO_CONFIRMATION, 1)

    with pytest.raises(MetricError, match="complete_service_level_sample_required"):
        metrics.evaluate(ServiceLevelTargets.specification_v1())
