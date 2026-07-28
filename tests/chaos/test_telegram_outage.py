"""Telegram heartbeat 장애 latch와 durable ordered alert replay 계약."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.control.telegram.delivery import (
    InMemoryTelegramDeliveryRepository,
    TelegramDelivery,
    TelegramDeliveryError,
    TelegramDeliveryState,
    TelegramDeliveryWorker,
    TelegramOutageGuard,
)

pytestmark = pytest.mark.chaos

NOW = datetime(2026, 7, 29, 4, 0, tzinfo=UTC)


def test_delivery_payload_rejects_secret_bearing_text_before_persistence() -> None:
    with pytest.raises(TelegramDeliveryError, match="secret_safe_telegram_text_required"):
        TelegramDelivery(
            delivery_id="unsafe-alert",
            sequence=1,
            idempotency_key="unsafe:1",
            text="bot_token=123456789:abcdefghijklmnopqrstuvwxyzABCDE",
            critical=True,
            created_at=NOW,
        )


class FlakyDeliveryTransport:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.sent: list[str] = []

    async def send_message(self, text: str) -> str:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("synthetic telegram outage")
        self.sent.append(text)
        return f"message-{len(self.sent)}"


def test_sixty_second_heartbeat_gap_pauses_and_twenty_four_hours_latches_input_loss() -> None:
    guard = TelegramOutageGuard()
    guard.record_poll_success(NOW)

    healthy = guard.evaluate(NOW + timedelta(seconds=60))
    paused = guard.evaluate(NOW + timedelta(seconds=60, microseconds=1))
    latched = guard.evaluate(NOW + timedelta(hours=24, microseconds=1))

    assert healthy.pause_new_exposure is False
    assert paused.pause_new_exposure is True
    assert paused.input_loss_latched is False
    assert latched.pause_new_exposure is True
    assert latched.input_loss_latched is True
    guard.record_poll_success(NOW + timedelta(hours=25))
    assert guard.evaluate(NOW + timedelta(hours=25)).pause_new_exposure is True


async def test_alerts_survive_outage_and_replay_strictly_in_sequence() -> None:
    repository = InMemoryTelegramDeliveryRepository()
    await repository.enqueue(
        TelegramDelivery(
            delivery_id="alert-1",
            sequence=1,
            idempotency_key="incident:1",
            text="첫 번째 위험 알림",
            critical=True,
            created_at=NOW,
        )
    )
    await repository.enqueue(
        TelegramDelivery(
            delivery_id="alert-2",
            sequence=2,
            idempotency_key="incident:2",
            text="두 번째 위험 알림",
            critical=True,
            created_at=NOW + timedelta(seconds=1),
        )
    )
    transport = FlakyDeliveryTransport(failures=1)
    worker = TelegramDeliveryWorker(
        repository=repository,
        transport=transport,
        clock=lambda: NOW + timedelta(minutes=1),
    )

    assert await worker.deliver_once() is TelegramDeliveryState.PENDING
    assert transport.sent == []
    assert await worker.deliver_once() is TelegramDeliveryState.ACKED
    assert await worker.deliver_once() is TelegramDeliveryState.ACKED
    assert transport.sent == ["첫 번째 위험 알림", "두 번째 위험 알림"]
