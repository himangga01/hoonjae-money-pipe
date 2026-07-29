"""Exact numeric Telegram authentication for one immutable private chat."""

from __future__ import annotations

import hashlib
import hmac
import re

from money_pipe.control.telegram.models import (
    AuthorizedTelegramUpdate,
    AuthorizedTelegramUpdateIssuer,
    AuthorizedTelegramUpdateVerifier,
    TelegramUpdate,
    TelegramUpdateKind,
    create_authorized_telegram_update_authority,
)
from money_pipe.domain.errors import SafeDomainError


class TelegramAuthError(SafeDomainError):
    """A Telegram update lacks the one configured private-chat authority."""


class TelegramAuthenticator:
    """Authenticate raw numeric IDs, then discard them in favor of hashes."""

    __slots__ = (
        "_authorized_chat_id",
        "_authorized_user_id",
        "_issuer",
        "_verifier",
    )

    def __init__(
        self,
        *,
        authorized_user_id: int,
        authorized_chat_id: int,
        identity_pepper: bytes,
        identity_key_version: str,
    ) -> None:
        for value in (authorized_user_id, authorized_chat_id):
            if isinstance(value, bool) or not isinstance(value, int) or value == 0:
                raise TelegramAuthError("numeric_telegram_identity_required")
        if (
            not isinstance(identity_pepper, bytes)
            or len(identity_pepper) < 32
        ):
            raise TelegramAuthError("telegram_identity_pepper_required")
        if (
            not isinstance(identity_key_version, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", identity_key_version)
            is None
        ):
            raise TelegramAuthError("telegram_identity_key_version_required")
        self._authorized_user_id = authorized_user_id
        self._authorized_chat_id = authorized_chat_id
        authority = create_authorized_telegram_update_authority(
            principal_ref=_identity_ref(
                "user",
                authorized_user_id,
                pepper=identity_pepper,
                key_version=identity_key_version,
            ),
            chat_ref=_identity_ref(
                "private-chat",
                authorized_chat_id,
                pepper=identity_pepper,
                key_version=identity_key_version,
            ),
        )
        self._issuer: AuthorizedTelegramUpdateIssuer = authority.issuer
        self._verifier: AuthorizedTelegramUpdateVerifier = authority.verifier

    @property
    def verifier(self) -> AuthorizedTelegramUpdateVerifier:
        """Return the router-side verifier paired to this exact authenticator."""
        return self._verifier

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
        return self._issuer.issue(update)

    def __repr__(self) -> str:
        return "TelegramAuthenticator(identity=<redacted>)"


def _identity_ref(
    kind: str,
    value: int,
    *,
    pepper: bytes,
    key_version: str,
) -> str:
    material = (
        f"money-pipe:telegram-identity:{key_version}:{kind}:{value}"
    ).encode("ascii")
    return "sha256:" + hmac.new(pepper, material, hashlib.sha256).hexdigest()


__all__ = ["TelegramAuthError", "TelegramAuthenticator"]
