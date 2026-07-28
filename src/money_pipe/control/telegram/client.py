"""Outbound-only Telegram Bot API long-polling client boundary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from money_pipe.control.telegram.models import TelegramUpdate
from money_pipe.domain.errors import SafeDomainError


class TelegramClientError(SafeDomainError):
    """The Bot API transport is unsafe or not initialized."""


@dataclass(frozen=True, slots=True)
class WebhookInfo:
    """Minimal webhook state required for the long-polling assertion."""

    url: str

    def __post_init__(self) -> None:
        if not isinstance(self.url, str):
            raise TelegramClientError("webhook_url_required")


class TelegramBotTransport(Protocol):
    async def delete_webhook(self, *, drop_pending_updates: bool) -> None: ...

    async def get_webhook_info(self) -> WebhookInfo: ...

    async def get_updates(
        self,
        *,
        offset: int,
        timeout: int,
        allowed_updates: tuple[str, ...],
    ) -> tuple[TelegramUpdate, ...]: ...

    async def answer_callback_query(self, callback_query_id: str) -> None: ...

    async def send_message(self, text: str) -> str: ...


class LongPollingTelegramClient:
    """Expose getUpdates only after proving that no webhook remains active."""

    __slots__ = ("_started", "_timeout_seconds", "_transport")
    ALLOWED_UPDATES = ("message", "callback_query")

    def __init__(
        self,
        *,
        transport: TelegramBotTransport,
        timeout_seconds: int = 30,
    ) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or timeout_seconds <= 0
        ):
            raise TelegramClientError("positive_poll_timeout_required")
        self._transport = transport
        self._timeout_seconds = timeout_seconds
        self._started = False

    async def start(self) -> None:
        """Disable webhook without deleting pending input, then verify the state."""
        await self._transport.delete_webhook(drop_pending_updates=False)
        info = await self._transport.get_webhook_info()
        if not isinstance(info, WebhookInfo) or info.url != "":
            raise TelegramClientError("webhook_must_be_empty")
        self._started = True

    async def get_updates(self, *, offset: int) -> tuple[TelegramUpdate, ...]:
        if not self._started:
            raise TelegramClientError("long_polling_client_not_started")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise TelegramClientError("nonnegative_polling_offset_required")
        updates = await self._transport.get_updates(
            offset=offset,
            timeout=self._timeout_seconds,
            allowed_updates=self.ALLOWED_UPDATES,
        )
        if not isinstance(updates, tuple) or not all(
            isinstance(update, TelegramUpdate) for update in updates
        ):
            raise TelegramClientError("canonical_telegram_updates_required")
        return updates

    async def answer_callback_query(self, callback_query_id: str) -> None:
        if not isinstance(callback_query_id, str) or not callback_query_id:
            raise TelegramClientError("callback_query_id_required")
        await self._transport.answer_callback_query(callback_query_id)

    async def send_message(self, text: str) -> str:
        if not self._started:
            raise TelegramClientError("long_polling_client_not_started")
        if not isinstance(text, str) or not text:
            raise TelegramClientError("telegram_message_required")
        return await self._transport.send_message(text)


__all__ = [
    "LongPollingTelegramClient",
    "TelegramBotTransport",
    "TelegramClientError",
    "WebhookInfo",
]
