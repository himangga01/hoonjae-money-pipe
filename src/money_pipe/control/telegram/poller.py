"""Durable update/callback dedupe with commit-before-offset processing."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from enum import StrEnum

from money_pipe.control.telegram.auth import TelegramAuthError, TelegramAuthenticator
from money_pipe.control.telegram.client import LongPollingTelegramClient
from money_pipe.control.telegram.models import AuthorizedTelegramUpdate, TelegramUpdate
from money_pipe.domain.errors import SafeDomainError


class TelegramPollingError(SafeDomainError):
    """Durable update state is inconsistent."""


class UpdateDisposition(StrEnum):
    APPLIED = "APPLIED"
    DUPLICATE_UPDATE = "DUPLICATE_UPDATE"
    DUPLICATE_CALLBACK = "DUPLICATE_CALLBACK"
    REJECTED = "REJECTED"


class InMemoryTelegramUpdateLedger:
    """Reference transaction boundary for receipt, callback, and watermark state."""

    __slots__ = ("_callbacks", "_lock", "_updates", "_watermark")

    def __init__(self) -> None:
        self._callbacks: set[str] = set()
        self._updates: dict[int, TelegramUpdate] = {}
        self._watermark: int | None = None
        self._lock = asyncio.Lock()

    async def commit(
        self,
        update: TelegramUpdate,
        transition: Callable[[], Awaitable[None]],
        *,
        rejected: bool = False,
    ) -> UpdateDisposition:
        """Commit transition and receipt together; failures leave no watermark."""
        if not isinstance(update, TelegramUpdate):
            raise TelegramPollingError("telegram_update_required")
        async with self._lock:
            existing = self._updates.get(update.update_id)
            if existing is not None:
                if existing != update:
                    raise TelegramPollingError("telegram_update_identity_conflict")
                return UpdateDisposition.DUPLICATE_UPDATE
            callback_id = update.callback_query_id
            callback_ref = (
                None
                if callback_id is None
                else "sha256:"
                + hashlib.sha256(
                    ("money-pipe:telegram-callback:" + callback_id).encode("utf-8")
                ).hexdigest()
            )
            if callback_ref is not None and callback_ref in self._callbacks:
                self._record(update)
                return UpdateDisposition.DUPLICATE_CALLBACK
            if not rejected:
                await transition()
            self._record(update)
            if callback_ref is not None:
                self._callbacks.add(callback_ref)
            return UpdateDisposition.REJECTED if rejected else UpdateDisposition.APPLIED

    async def next_offset(self) -> int:
        async with self._lock:
            return 0 if self._watermark is None else self._watermark + 1

    def _record(self, update: TelegramUpdate) -> None:
        self._updates[update.update_id] = update
        if self._watermark is None or update.update_id > self._watermark:
            self._watermark = update.update_id


class TelegramPoller:
    """Authenticate and commit each update before requesting a later offset."""

    __slots__ = ("_authenticator", "_client", "_handler", "_ledger")

    def __init__(
        self,
        *,
        client: LongPollingTelegramClient,
        authenticator: TelegramAuthenticator,
        ledger: InMemoryTelegramUpdateLedger,
        handler: Callable[[AuthorizedTelegramUpdate], Awaitable[None]],
    ) -> None:
        self._client = client
        self._authenticator = authenticator
        self._ledger = ledger
        self._handler = handler

    async def poll_once(self) -> tuple[UpdateDisposition, ...]:
        offset = await self._ledger.next_offset()
        updates = await self._client.get_updates(offset=offset)
        dispositions: list[UpdateDisposition] = []
        for update in sorted(updates, key=lambda item: item.update_id):
            try:
                authorized = self._authenticator.authorize(update)
            except TelegramAuthError:
                async def no_transition() -> None:
                    return None

                disposition = await self._ledger.commit(
                    update,
                    no_transition,
                    rejected=True,
                )
                dispositions.append(disposition)
                if update.callback_query_id is not None:
                    await self._client.answer_callback_query(update.callback_query_id)
                continue

            async def transition(
                current: AuthorizedTelegramUpdate = authorized,
            ) -> None:
                await self._handler(current)

            try:
                disposition = await self._ledger.commit(update, transition)
            finally:
                if update.callback_query_id is not None:
                    await self._client.answer_callback_query(update.callback_query_id)
            dispositions.append(disposition)
        return tuple(dispositions)


__all__ = [
    "InMemoryTelegramUpdateLedger",
    "TelegramPoller",
    "TelegramPollingError",
    "UpdateDisposition",
]
