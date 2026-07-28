"""Durable, ordered Telegram notification delivery and outage latching."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from money_pipe.audit.redaction import redact_and_hash
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc


class TelegramDeliveryError(SafeDomainError):
    """A delivery row or transition is unsafe."""


class PermanentTelegramDeliveryError(TelegramDeliveryError):
    """The payload is permanently undeliverable and must be poisoned."""


class TelegramDeliveryState(StrEnum):
    PENDING = "PENDING"
    CLAIMED = "CLAIMED"
    ACKED = "ACKED"
    POISON = "POISON"


@dataclass(frozen=True, slots=True)
class TelegramDelivery:
    delivery_id: str
    sequence: int
    idempotency_key: str
    text: str
    critical: bool
    created_at: datetime
    state: TelegramDeliveryState = TelegramDeliveryState.PENDING
    external_message_ref: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.delivery_id, str)
            or not self.delivery_id
            or isinstance(self.sequence, bool)
            or not isinstance(self.sequence, int)
            or self.sequence < 0
            or not isinstance(self.idempotency_key, str)
            or not self.idempotency_key
            or not isinstance(self.text, str)
            or not self.text
            or not isinstance(self.critical, bool)
            or not isinstance(self.state, TelegramDeliveryState)
        ):
            raise TelegramDeliveryError("canonical_telegram_delivery_required")
        try:
            ensure_utc(self.created_at)
        except TypeError, ValueError:
            raise TelegramDeliveryError("utc_telegram_delivery_time_required") from None
        if redact_and_hash(self.text).redacted_canonical_text != self.text:
            raise TelegramDeliveryError("secret_safe_telegram_text_required")


class InMemoryTelegramDeliveryRepository:
    """Reference durable queue that never overtakes an older unacked alert."""

    __slots__ = ("_idempotency", "_lock", "_rows", "_sequences")

    def __init__(self) -> None:
        self._rows: dict[str, TelegramDelivery] = {}
        self._idempotency: dict[str, str] = {}
        self._sequences: dict[int, str] = {}
        self._lock = asyncio.Lock()

    async def enqueue(self, delivery: TelegramDelivery) -> TelegramDelivery:
        async with self._lock:
            existing_id = self._idempotency.get(delivery.idempotency_key)
            if existing_id is not None:
                existing = self._rows[existing_id]
                if existing != delivery:
                    raise TelegramDeliveryError("telegram_delivery_identity_conflict")
                return existing
            if delivery.delivery_id in self._rows or delivery.sequence in self._sequences:
                raise TelegramDeliveryError("telegram_delivery_identity_conflict")
            self._rows[delivery.delivery_id] = delivery
            self._idempotency[delivery.idempotency_key] = delivery.delivery_id
            self._sequences[delivery.sequence] = delivery.delivery_id
            return delivery

    async def claim_next(self) -> TelegramDelivery | None:
        async with self._lock:
            unfinished = sorted(
                (
                    row
                    for row in self._rows.values()
                    if row.state is not TelegramDeliveryState.ACKED
                ),
                key=lambda row: (row.sequence, row.delivery_id),
            )
            if not unfinished:
                return None
            row = unfinished[0]
            if row.state is TelegramDeliveryState.POISON:
                return None
            if row.state is TelegramDeliveryState.CLAIMED:
                return None
            claimed = replace(row, state=TelegramDeliveryState.CLAIMED)
            self._rows[row.delivery_id] = claimed
            return claimed

    async def release(self, delivery_id: str) -> TelegramDelivery:
        return await self._transition(delivery_id, TelegramDeliveryState.PENDING)

    async def ack(self, delivery_id: str, external_ref: str) -> TelegramDelivery:
        if not isinstance(external_ref, str) or not external_ref:
            raise TelegramDeliveryError("telegram_external_reference_required")
        return await self._transition(
            delivery_id,
            TelegramDeliveryState.ACKED,
            external_ref=external_ref,
        )

    async def poison(self, delivery_id: str) -> TelegramDelivery:
        return await self._transition(delivery_id, TelegramDeliveryState.POISON)

    async def _transition(
        self,
        delivery_id: str,
        state: TelegramDeliveryState,
        *,
        external_ref: str | None = None,
    ) -> TelegramDelivery:
        async with self._lock:
            row = self._rows.get(delivery_id)
            if row is None or row.state is not TelegramDeliveryState.CLAIMED:
                raise TelegramDeliveryError("claimed_telegram_delivery_required")
            changed = replace(
                row,
                state=state,
                external_message_ref=external_ref,
            )
            self._rows[delivery_id] = changed
            return changed


class TelegramMessageTransport(Protocol):
    async def send_message(self, text: str) -> str: ...


class TelegramDeliveryWorker:
    """Attempt one oldest delivery and retain it durably across transient failure."""

    __slots__ = ("_clock", "_repository", "_transport")

    def __init__(
        self,
        *,
        repository: InMemoryTelegramDeliveryRepository,
        transport: TelegramMessageTransport,
        clock,
    ) -> None:
        self._repository = repository
        self._transport = transport
        self._clock = clock

    async def deliver_once(self) -> TelegramDeliveryState | None:
        row = await self._repository.claim_next()
        if row is None:
            return None
        try:
            external_ref = await self._transport.send_message(row.text)
        except PermanentTelegramDeliveryError:
            await self._repository.poison(row.delivery_id)
            return TelegramDeliveryState.POISON
        except Exception:
            await self._repository.release(row.delivery_id)
            return TelegramDeliveryState.PENDING
        await self._repository.ack(row.delivery_id, external_ref)
        ensure_utc(self._clock())
        return TelegramDeliveryState.ACKED


@dataclass(frozen=True, slots=True)
class TelegramOutageDecision:
    pause_new_exposure: bool
    input_loss_latched: bool
    reason: str


class TelegramOutageGuard:
    """Latch a 60-second control-plane pause and a 24-hour input-loss incident."""

    HEARTBEAT_LIMIT = timedelta(seconds=60)
    INPUT_RETENTION_LIMIT = timedelta(hours=24)

    __slots__ = ("_input_loss_latched", "_last_heartbeat", "_pause_latched")

    def __init__(self) -> None:
        self._last_heartbeat: datetime | None = None
        self._pause_latched = False
        self._input_loss_latched = False

    def record_poll_success(self, at: datetime) -> None:
        current = ensure_utc(at)
        if self._last_heartbeat is not None and current < self._last_heartbeat:
            raise TelegramDeliveryError("telegram_heartbeat_time_regression")
        self._last_heartbeat = current

    def record_critical_delivery_success(self, at: datetime) -> None:
        self.record_poll_success(at)

    def evaluate(self, now: datetime) -> TelegramOutageDecision:
        current = ensure_utc(now)
        if self._last_heartbeat is None:
            self._pause_latched = True
            return TelegramOutageDecision(True, self._input_loss_latched, "heartbeat_absent")
        gap = current - self._last_heartbeat
        if gap > self.HEARTBEAT_LIMIT:
            self._pause_latched = True
        if gap > self.INPUT_RETENTION_LIMIT:
            self._input_loss_latched = True
            self._pause_latched = True
        reason = (
            "telegram_input_loss"
            if self._input_loss_latched
            else "telegram_heartbeat_stale"
            if self._pause_latched
            else "healthy"
        )
        return TelegramOutageDecision(
            pause_new_exposure=self._pause_latched,
            input_loss_latched=self._input_loss_latched,
            reason=reason,
        )

    def clear_after_replay_and_reconciliation(self) -> None:
        """Clear only the heartbeat pause; a 24-hour input-loss latch is manual."""
        if self._input_loss_latched:
            raise TelegramDeliveryError("input_loss_incident_requires_explicit_closure")
        if self._last_heartbeat is None:
            raise TelegramDeliveryError("healthy_heartbeat_required")
        self._pause_latched = False


__all__ = [
    "InMemoryTelegramDeliveryRepository",
    "PermanentTelegramDeliveryError",
    "TelegramDelivery",
    "TelegramDeliveryError",
    "TelegramDeliveryState",
    "TelegramDeliveryWorker",
    "TelegramOutageDecision",
    "TelegramOutageGuard",
]
