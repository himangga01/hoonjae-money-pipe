"""Durable update/callback dedupe with commit-before-offset processing."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class TelegramUpdateDigestReceipt:
    """Secret-free process receipt retaining no raw Telegram payload fields."""

    update_id: int
    payload_hash: str
    callback_ref: str | None


class InMemoryTelegramUpdateLedger:
    """Reference transaction boundary for receipt, callback, and watermark state."""

    __slots__ = (
        "_callback_key",
        "_callbacks",
        "_lock",
        "_payload_key",
        "_receipt_key_version",
        "_updates",
        "_watermark",
    )

    def __init__(
        self,
        *,
        receipt_pepper: bytes,
        receipt_key_version: str,
    ) -> None:
        if (
            not isinstance(receipt_pepper, bytes)
            or len(receipt_pepper) < 32
        ):
            raise TelegramPollingError("telegram_receipt_pepper_required")
        if (
            not isinstance(receipt_key_version, str)
            or re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}",
                receipt_key_version,
            )
            is None
        ):
            raise TelegramPollingError(
                "telegram_receipt_key_version_required"
            )
        self._payload_key = hmac.new(
            receipt_pepper,
            (
                "money-pipe:telegram-ledger:"
                f"{receipt_key_version}:payload-key"
            ).encode("ascii"),
            hashlib.sha256,
        ).digest()
        self._callback_key = hmac.new(
            receipt_pepper,
            (
                "money-pipe:telegram-ledger:"
                f"{receipt_key_version}:callback-key"
            ).encode("ascii"),
            hashlib.sha256,
        ).digest()
        self._receipt_key_version = receipt_key_version
        self._callbacks: set[str] = set()
        self._updates: dict[int, TelegramUpdateDigestReceipt] = {}
        self._watermark: int | None = None
        self._lock = asyncio.Lock()

    @property
    def receipts(self) -> tuple[TelegramUpdateDigestReceipt, ...]:
        """Expose only canonical digest receipts for deterministic inspection."""
        return tuple(self._updates[key] for key in sorted(self._updates))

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
        receipt = _digest_receipt(
            update,
            payload_key=self._payload_key,
            callback_key=self._callback_key,
            key_version=self._receipt_key_version,
        )
        async with self._lock:
            existing = self._updates.get(update.update_id)
            if existing is not None:
                if existing != receipt:
                    raise TelegramPollingError("telegram_update_identity_conflict")
                return UpdateDisposition.DUPLICATE_UPDATE
            callback_ref = receipt.callback_ref
            if callback_ref is not None and callback_ref in self._callbacks:
                self._record(receipt)
                return UpdateDisposition.DUPLICATE_CALLBACK
            if not rejected:
                await transition()
            self._record(receipt)
            if callback_ref is not None:
                self._callbacks.add(callback_ref)
            return UpdateDisposition.REJECTED if rejected else UpdateDisposition.APPLIED

    async def next_offset(self) -> int:
        async with self._lock:
            return 0 if self._watermark is None else self._watermark + 1

    def _record(self, receipt: TelegramUpdateDigestReceipt) -> None:
        self._updates[receipt.update_id] = receipt
        if self._watermark is None or receipt.update_id > self._watermark:
            self._watermark = receipt.update_id


def _digest_receipt(
    update: TelegramUpdate,
    *,
    payload_key: bytes,
    callback_key: bytes,
    key_version: str,
) -> TelegramUpdateDigestReceipt:
    callback_ref = (
        None
        if update.callback_query_id is None
        else f"hmac-sha256:{key_version}:"
        + hmac.new(
            callback_key,
            (
                "money-pipe:telegram-callback:"
                + update.callback_query_id
            ).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
    )
    canonical = json.dumps(
        (
            "TELEGRAM_UPDATE_DIGEST_V1",
            update.update_id,
            update.kind.value,
            update.user_id,
            update.chat_id,
            update.chat_type,
            update.received_at.isoformat(),
            update.text,
            update.callback_query_id,
            update.callback_data,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return TelegramUpdateDigestReceipt(
        update_id=update.update_id,
        payload_hash=(
            f"hmac-sha256:{key_version}:"
            + hmac.new(payload_key, canonical, hashlib.sha256).hexdigest()
        ),
        callback_ref=callback_ref,
    )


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
    "TelegramUpdateDigestReceipt",
    "TelegramPoller",
    "TelegramPollingError",
    "UpdateDisposition",
]
