"""Exact numeric Telegram authentication for one immutable private chat."""

from __future__ import annotations

import hashlib

from money_pipe.control.telegram.models import (
    _AUTHORIZED_UPDATE_SEAL,
    AuthorizedTelegramUpdate,
    TelegramUpdate,
    TelegramUpdateKind,
)
from money_pipe.domain.errors import SafeDomainError


class TelegramAuthError(SafeDomainError):
    """A Telegram update lacks the one configured private-chat authority."""


class TelegramAuthenticator:
    """Authenticate raw numeric IDs, then discard them in favor of hashes."""

    __slots__ = ("_authorized_chat_id", "_authorized_user_id")

    def __init__(self, *, authorized_user_id: int, authorized_chat_id: int) -> None:
        for value in (authorized_user_id, authorized_chat_id):
            if isinstance(value, bool) or not isinstance(value, int) or value == 0:
                raise TelegramAuthError("numeric_telegram_identity_required")
        self._authorized_user_id = authorized_user_id
        self._authorized_chat_id = authorized_chat_id

    def authorize(self, update: TelegramUpdate) -> AuthorizedTelegramUpdate:
        """Return a hash-only DTO for the exact private user/chat tuple."""
        if not isinstance(update, TelegramUpdate):
            raise TelegramAuthError("telegram_update_required")
        if (
            update.kind
            not in {TelegramUpdateKind.MESSAGE, TelegramUpdateKind.CALLBACK_QUERY}
            or update.chat_type != "private"
            or update.user_id != self._authorized_user_id
            or update.chat_id != self._authorized_chat_id
        ):
            raise TelegramAuthError("unauthorized_telegram_update")
        return AuthorizedTelegramUpdate._mint(
            seal=_AUTHORIZED_UPDATE_SEAL,
            update_id=update.update_id,
            kind=update.kind,
            principal_ref=_identity_ref("user", self._authorized_user_id),
            chat_ref=_identity_ref("private-chat", self._authorized_chat_id),
            received_at=update.received_at,
            text=update.text,
            callback_query_id=update.callback_query_id,
            callback_data=update.callback_data,
        )

    def __repr__(self) -> str:
        return "TelegramAuthenticator(identity=<redacted>)"


def _identity_ref(kind: str, value: int) -> str:
    material = f"money-pipe:telegram:{kind}:{value}".encode("ascii")
    return "sha256:" + hashlib.sha256(material).hexdigest()


__all__ = ["TelegramAuthError", "TelegramAuthenticator"]
