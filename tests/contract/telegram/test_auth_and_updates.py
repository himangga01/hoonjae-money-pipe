"""Telegram 숫자 ID 인증, long polling, 중복 제거와 commit-before-offset 계약."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from money_pipe.control.telegram.auth import (
    TelegramAuthError,
    TelegramAuthenticator,
)
from money_pipe.control.telegram.client import (
    LongPollingTelegramClient,
    TelegramClientError,
    WebhookInfo,
)
from money_pipe.control.telegram.models import TelegramUpdate, TelegramUpdateKind
from money_pipe.control.telegram.poller import (
    InMemoryTelegramUpdateLedger,
    TelegramPoller,
    UpdateDisposition,
)

pytestmark = pytest.mark.contract

NOW = datetime(2026, 7, 29, 1, 0, tzinfo=UTC)


def _message(update_id: int = 10, *, user_id: int = 101, chat_id: int = 202) -> TelegramUpdate:
    return TelegramUpdate(
        update_id=update_id,
        kind=TelegramUpdateKind.MESSAGE,
        user_id=user_id,
        chat_id=chat_id,
        chat_type="private",
        text="/status",
        received_at=NOW,
    )


def _callback(update_id: int, callback_query_id: str) -> TelegramUpdate:
    return TelegramUpdate(
        update_id=update_id,
        kind=TelegramUpdateKind.CALLBACK_QUERY,
        user_id=101,
        chat_id=202,
        chat_type="private",
        callback_query_id=callback_query_id,
        callback_data="confirm:challenge",
        received_at=NOW,
    )


class FakeBotTransport:
    def __init__(
        self,
        *,
        webhook_url: str = "",
        batches: list[tuple[TelegramUpdate, ...]] | None = None,
    ) -> None:
        self.webhook_url = webhook_url
        self.batches = list(batches or [])
        self.delete_calls: list[bool] = []
        self.poll_calls: list[tuple[int, int, tuple[str, ...]]] = []
        self.callback_acks: list[str] = []
        self.sent: list[str] = []

    async def delete_webhook(self, *, drop_pending_updates: bool) -> None:
        self.delete_calls.append(drop_pending_updates)

    async def get_webhook_info(self) -> WebhookInfo:
        return WebhookInfo(url=self.webhook_url)

    async def get_updates(
        self,
        *,
        offset: int,
        timeout: int,
        allowed_updates: tuple[str, ...],
    ) -> tuple[TelegramUpdate, ...]:
        self.poll_calls.append((offset, timeout, allowed_updates))
        return self.batches.pop(0) if self.batches else ()

    async def answer_callback_query(self, callback_query_id: str) -> None:
        self.callback_acks.append(callback_query_id)

    async def send_message(self, text: str) -> str:
        self.sent.append(text)
        return f"message-{len(self.sent)}"


def test_authentication_uses_exact_numeric_user_and_private_chat_without_repr_leak() -> None:
    authenticator = TelegramAuthenticator(authorized_user_id=101, authorized_chat_id=202)

    authorized = authenticator.authorize(_message())

    assert authorized.update_id == 10
    assert authorized.principal_ref.startswith("sha256:")
    assert authorized.chat_ref.startswith("sha256:")
    assert "101" not in repr(authenticator)
    assert "202" not in repr(authenticator)
    assert "101" not in repr(authorized)
    assert "202" not in repr(authorized)


@pytest.mark.parametrize(
    "update",
    [
        _message(user_id=999),
        _message(chat_id=999),
        TelegramUpdate(
            update_id=10,
            kind=TelegramUpdateKind.MESSAGE,
            user_id=101,
            chat_id=202,
            chat_type="group",
            text="/status",
            received_at=NOW,
        ),
        TelegramUpdate(
            update_id=10,
            kind=TelegramUpdateKind.EDITED_MESSAGE,
            user_id=101,
            chat_id=202,
            chat_type="private",
            text="/stop",
            received_at=NOW,
        ),
        TelegramUpdate(
            update_id=10,
            kind=TelegramUpdateKind.CHANNEL_POST,
            user_id=101,
            chat_id=202,
            chat_type="channel",
            text="/stop",
            received_at=NOW,
        ),
        TelegramUpdate(
            update_id=10,
            kind=TelegramUpdateKind.BUSINESS_MESSAGE,
            user_id=101,
            chat_id=202,
            chat_type="private",
            text="/stop",
            received_at=NOW,
        ),
    ],
)
def test_forged_or_noncanonical_updates_never_authorize(update: TelegramUpdate) -> None:
    authenticator = TelegramAuthenticator(authorized_user_id=101, authorized_chat_id=202)

    with pytest.raises(TelegramAuthError):
        authenticator.authorize(update)


async def test_client_disables_webhook_without_dropping_pending_updates() -> None:
    transport = FakeBotTransport()
    client = LongPollingTelegramClient(transport=transport, timeout_seconds=25)

    await client.start()
    updates = await client.get_updates(offset=17)

    assert updates == ()
    assert transport.delete_calls == [False]
    assert transport.poll_calls == [
        (17, 25, ("message", "callback_query")),
    ]


async def test_client_fails_closed_when_webhook_remains_configured() -> None:
    client = LongPollingTelegramClient(
        transport=FakeBotTransport(webhook_url="https://forbidden.invalid/hook")
    )

    with pytest.raises(TelegramClientError, match="webhook_must_be_empty"):
        await client.start()


async def test_handler_failure_cannot_advance_durable_offset() -> None:
    update = _message()
    transport = FakeBotTransport(batches=[(update,), (update,)])
    client = LongPollingTelegramClient(transport=transport)
    ledger = InMemoryTelegramUpdateLedger()
    attempts = 0

    async def handler(_authorized: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("synthetic transition failure")

    poller = TelegramPoller(
        client=client,
        authenticator=TelegramAuthenticator(authorized_user_id=101, authorized_chat_id=202),
        ledger=ledger,
        handler=handler,
    )
    await client.start()

    with pytest.raises(RuntimeError, match="synthetic transition failure"):
        await poller.poll_once()
    assert await ledger.next_offset() == 0

    assert await poller.poll_once() == (UpdateDisposition.APPLIED,)
    assert await ledger.next_offset() == 11
    assert [call[0] for call in transport.poll_calls] == [0, 0]


async def test_update_and_callback_replays_do_not_repeat_domain_transition_but_are_acked() -> None:
    first = _callback(11, "callback-1")
    replay = _callback(12, "callback-1")
    transport = FakeBotTransport(batches=[(first, replay)])
    client = LongPollingTelegramClient(transport=transport)
    ledger = InMemoryTelegramUpdateLedger()
    handled: list[int] = []

    async def handler(authorized: object) -> None:
        handled.append(authorized.update_id)  # type: ignore[attr-defined]

    poller = TelegramPoller(
        client=client,
        authenticator=TelegramAuthenticator(authorized_user_id=101, authorized_chat_id=202),
        ledger=ledger,
        handler=handler,
    )
    await client.start()

    result = await poller.poll_once()

    assert result == (
        UpdateDisposition.APPLIED,
        UpdateDisposition.DUPLICATE_CALLBACK,
    )
    assert handled == [11]
    assert transport.callback_acks == ["callback-1", "callback-1"]
    assert await ledger.next_offset() == 13

