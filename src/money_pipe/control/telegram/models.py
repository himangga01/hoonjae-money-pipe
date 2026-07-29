"""Immutable, secret-conscious Telegram update DTOs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final, Self

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc


class TelegramModelError(SafeDomainError):
    """A Telegram payload cannot cross the deterministic ingress boundary."""


class TelegramUpdateKind(StrEnum):
    """Only MESSAGE and CALLBACK_QUERY may become control commands."""

    MESSAGE = "MESSAGE"
    CALLBACK_QUERY = "CALLBACK_QUERY"
    EDITED_MESSAGE = "EDITED_MESSAGE"
    CHANNEL_POST = "CHANNEL_POST"
    BUSINESS_MESSAGE = "BUSINESS_MESSAGE"


_AUTHORIZED_UPDATE_FACTORY_SEAL: Final = object()


@dataclass(frozen=True, slots=True, repr=False)
class TelegramUpdate:
    """Raw in-memory Bot API fields; representation never reveals numeric IDs."""

    update_id: int
    kind: TelegramUpdateKind
    user_id: int | None
    chat_id: int | None
    chat_type: str
    received_at: datetime
    text: str | None = None
    callback_query_id: str | None = None
    callback_data: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.update_id, bool)
            or not isinstance(self.update_id, int)
            or self.update_id < 0
        ):
            raise TelegramModelError("nonnegative_update_id_required")
        if not isinstance(self.kind, TelegramUpdateKind):
            raise TelegramModelError("telegram_update_kind_required")
        for value in (self.user_id, self.chat_id):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value == 0
            ):
                raise TelegramModelError("numeric_telegram_identity_required")
        if not isinstance(self.chat_type, str) or not self.chat_type:
            raise TelegramModelError("telegram_chat_type_required")
        try:
            ensure_utc(self.received_at)
        except TypeError, ValueError:
            raise TelegramModelError("utc_telegram_received_at_required") from None
        if self.kind is TelegramUpdateKind.MESSAGE:
            if not isinstance(self.text, str) or not self.text:
                raise TelegramModelError("telegram_message_text_required")
            if self.callback_query_id is not None or self.callback_data is not None:
                raise TelegramModelError("telegram_message_callback_forbidden")
        elif self.kind is TelegramUpdateKind.CALLBACK_QUERY:
            if (
                not isinstance(self.callback_query_id, str)
                or not self.callback_query_id
                or not isinstance(self.callback_data, str)
                or not self.callback_data
            ):
                raise TelegramModelError("telegram_callback_payload_required")

    def __repr__(self) -> str:
        return (
            "TelegramUpdate("
            f"update_id={self.update_id}, kind={self.kind.value!r}, "
            "identity=<redacted>)"
        )


@dataclass(frozen=True, slots=True, repr=False, init=False)
class AuthorizedTelegramUpdate:
    """Authenticated update with only hashed identity references."""

    update_id: int
    kind: TelegramUpdateKind
    principal_ref: str
    chat_ref: str
    received_at: datetime
    text: str | None = None
    callback_query_id: str | None = None
    callback_data: str | None = None
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise TypeError("authorized_telegram_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        factory_seal: object,
        issuer_seal: object,
        update_id: int,
        kind: TelegramUpdateKind,
        principal_ref: str,
        chat_ref: str,
        received_at: datetime,
        text: str | None,
        callback_query_id: str | None,
        callback_data: str | None,
    ) -> Self:
        if factory_seal is not _AUTHORIZED_UPDATE_FACTORY_SEAL:
            raise TypeError("authorized_telegram_factory_required")
        if (
            isinstance(update_id, bool)
            or not isinstance(update_id, int)
            or update_id < 0
            or not isinstance(kind, TelegramUpdateKind)
            or not is_canonical_sha256_reference(principal_ref)
            or not is_canonical_sha256_reference(chat_ref)
        ):
            raise TelegramModelError("authorized_telegram_update_required")
        try:
            ensure_utc(received_at)
        except TypeError, ValueError:
            raise TelegramModelError("utc_telegram_received_at_required") from None
        instance = object.__new__(cls)
        for name, value in (
            ("update_id", update_id),
            ("kind", kind),
            ("principal_ref", principal_ref),
            ("chat_ref", chat_ref),
            ("received_at", received_at),
            ("text", text),
            ("callback_query_id", callback_query_id),
            ("callback_data", callback_data),
            ("_issuer_seal", issuer_seal),
        ):
            object.__setattr__(instance, name, value)
        return instance

    def __repr__(self) -> str:
        return (
            "AuthorizedTelegramUpdate("
            f"update_id={self.update_id}, kind={self.kind.value!r}, "
            "identity=<hashed>)"
        )


class AuthorizedTelegramUpdateIssuer:
    """Mint updates for one exact authenticated principal/chat composition."""

    __slots__ = ("_chat_ref", "_issuer_seal", "_principal_ref")

    def __init__(
        self,
        *,
        factory_seal: object,
        issuer_seal: object,
        principal_ref: str,
        chat_ref: str,
    ) -> None:
        if (
            factory_seal is not _AUTHORIZED_UPDATE_FACTORY_SEAL
            or not is_canonical_sha256_reference(principal_ref)
            or not is_canonical_sha256_reference(chat_ref)
        ):
            raise TypeError("authorized_telegram_authority_factory_required")
        self._issuer_seal = issuer_seal
        self._principal_ref = principal_ref
        self._chat_ref = chat_ref

    def issue(self, update: TelegramUpdate) -> AuthorizedTelegramUpdate:
        if not isinstance(update, TelegramUpdate):
            raise TelegramModelError("telegram_update_required")
        return AuthorizedTelegramUpdate._mint(
            factory_seal=_AUTHORIZED_UPDATE_FACTORY_SEAL,
            issuer_seal=self._issuer_seal,
            update_id=update.update_id,
            kind=update.kind,
            principal_ref=self._principal_ref,
            chat_ref=self._chat_ref,
            received_at=update.received_at,
            text=update.text,
            callback_query_id=update.callback_query_id,
            callback_data=update.callback_data,
        )


class AuthorizedTelegramUpdateVerifier:
    """Verify one exact authenticator issuer and expected identity references."""

    __slots__ = ("_chat_ref", "_issuer_seal", "_principal_ref")

    def __init__(
        self,
        *,
        factory_seal: object,
        issuer_seal: object,
        principal_ref: str,
        chat_ref: str,
    ) -> None:
        if (
            factory_seal is not _AUTHORIZED_UPDATE_FACTORY_SEAL
            or not is_canonical_sha256_reference(principal_ref)
            or not is_canonical_sha256_reference(chat_ref)
        ):
            raise TypeError("authorized_telegram_authority_factory_required")
        self._issuer_seal = issuer_seal
        self._principal_ref = principal_ref
        self._chat_ref = chat_ref

    def verify(self, update: object) -> AuthorizedTelegramUpdate:
        if (
            type(update) is not AuthorizedTelegramUpdate
            or getattr(update, "_issuer_seal", None) is not self._issuer_seal
            or update.principal_ref != self._principal_ref
            or update.chat_ref != self._chat_ref
        ):
            raise TelegramModelError("authorized_telegram_update_required")
        return update


@dataclass(frozen=True, slots=True)
class AuthorizedTelegramUpdateAuthorityPair:
    issuer: AuthorizedTelegramUpdateIssuer
    verifier: AuthorizedTelegramUpdateVerifier


def create_authorized_telegram_update_authority(
    *,
    principal_ref: str,
    chat_ref: str,
) -> AuthorizedTelegramUpdateAuthorityPair:
    """Create one authenticator/router authority pair for exact identity refs."""
    issuer_seal = object()
    return AuthorizedTelegramUpdateAuthorityPair(
        issuer=AuthorizedTelegramUpdateIssuer(
            factory_seal=_AUTHORIZED_UPDATE_FACTORY_SEAL,
            issuer_seal=issuer_seal,
            principal_ref=principal_ref,
            chat_ref=chat_ref,
        ),
        verifier=AuthorizedTelegramUpdateVerifier(
            factory_seal=_AUTHORIZED_UPDATE_FACTORY_SEAL,
            issuer_seal=issuer_seal,
            principal_ref=principal_ref,
            chat_ref=chat_ref,
        ),
    )


def require_authorized_telegram_update(
    update: object,
    *,
    verifier: AuthorizedTelegramUpdateVerifier,
) -> AuthorizedTelegramUpdate:
    """Accept only a DTO minted for the router's exact authenticator pair."""
    if not isinstance(verifier, AuthorizedTelegramUpdateVerifier):
        raise TelegramModelError("authorized_telegram_verifier_required")
    return verifier.verify(update)


__all__ = [
    "AuthorizedTelegramUpdate",
    "AuthorizedTelegramUpdateAuthorityPair",
    "AuthorizedTelegramUpdateIssuer",
    "AuthorizedTelegramUpdateVerifier",
    "TelegramModelError",
    "TelegramUpdate",
    "TelegramUpdateKind",
    "create_authorized_telegram_update_authority",
    "require_authorized_telegram_update",
]
