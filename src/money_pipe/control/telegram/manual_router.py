"""Fail-closed Telegram ingress for confirmed manual trading commands."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol, cast

from money_pipe.control.confirmation import confirmation_nonce_hash
from money_pipe.control.telegram.authority import (
    ManualIngressCapability,
    ManualIngressIssuer,
)
from money_pipe.domain.errors import SafeDomainError
from money_pipe.persistence.confirmation import TelegramUpdateReceipt

_SHA256_REF = re.compile(r"sha256:[0-9a-f]{64}\Z")
_MANUAL_PRODUCER = "MANUAL_TRADING_SERVICE"


class ManualTelegramRouterError(SafeDomainError):
    """Stable router rejection that never reflects ingress identity or payload data."""


class TelegramPrincipal(Protocol):
    """Structural hashed Telegram identity accepted at the ingress boundary."""

    @property
    def principal_ref(self) -> str | None: ...

    @property
    def chat_ref(self) -> str | None: ...

    @property
    def chat_type(self) -> str: ...


class ClosedManualCommand(Protocol):
    """Secret-free authority DTO produced by the deterministic manual service."""

    @property
    def command_id(self) -> str: ...

    @property
    def intent_id(self) -> str: ...

    @property
    def principal_ref(self) -> str: ...

    @property
    def telegram_receipt_ref(self) -> str: ...

    @property
    def parser_result_hash(self) -> str: ...

    @property
    def preview_hash(self) -> str: ...

    @property
    def confirmation_ref(self) -> str: ...

    @property
    def producer(self) -> object: ...


class ConsumedConfirmation(Protocol):
    """Structural one-use confirmation evidence supplied to the router."""

    @property
    def confirmation_ref(self) -> str: ...

    @property
    def callback_ref(self) -> str: ...

    @property
    def consumed_at(self) -> datetime: ...


class ManualTradingService(Protocol):
    """Only downstream port exposed by the Telegram router."""

    async def prepare(
        self,
        *,
        raw_text: str,
        budget: Decimal,
        receipt: TelegramUpdateReceipt,
        ingress: ManualIngressCapability,
    ) -> object: ...

    async def confirm(
        self,
        *,
        preview_id: str,
        nonce: str,
        receipt: TelegramUpdateReceipt,
        ingress: ManualIngressCapability,
    ) -> object: ...

    async def submit_confirmed(
        self,
        command: ClosedManualCommand,
        confirmation: ConsumedConfirmation,
    ) -> str: ...

    def require_ingress_issuer(self, issuer: ManualIngressIssuer) -> None: ...

    async def next_polling_offset(self) -> int: ...


class ManualTelegramRouter:
    """Authenticate first and delegate all replay handling to durable receipts."""

    __slots__ = (
        "_authorized_chat_ref",
        "_authorized_principal_ref",
        "_clock",
        "_ingress_issuer",
        "_manual_service",
    )

    def __init__(
        self,
        *,
        authorized_principal: TelegramPrincipal,
        manual_service: ManualTradingService,
        ingress_issuer: ManualIngressIssuer,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        principal_ref, chat_ref, chat_type = _principal_fields(
            authorized_principal,
            error_code="authorized_private_principal_required",
        )
        if (
            chat_type != "private"
            or not _is_sha256_ref(principal_ref)
            or not _is_sha256_ref(chat_ref)
        ):
            raise ManualTelegramRouterError("authorized_private_principal_required")
        if type(ingress_issuer) is not ManualIngressIssuer or not ingress_issuer.binds(
            cast(str, principal_ref), cast(str, chat_ref)
        ):
            raise ManualTelegramRouterError("paired_ingress_issuer_required")
        try:
            submit = getattr(manual_service, "submit_confirmed", None)
            require_issuer = getattr(manual_service, "require_ingress_issuer", None)
        except Exception:
            raise ManualTelegramRouterError("manual_service_required") from None
        if not callable(submit) or not callable(require_issuer):
            raise ManualTelegramRouterError("manual_service_required")
        try:
            require_issuer(ingress_issuer)
        except Exception:
            raise ManualTelegramRouterError("paired_ingress_issuer_required") from None
        self._authorized_principal_ref = cast(str, principal_ref)
        self._authorized_chat_ref = cast(str, chat_ref)
        self._ingress_issuer = ingress_issuer
        self._manual_service = manual_service
        self._clock = clock or (lambda: datetime.now(UTC))

    async def submit_confirmed(
        self,
        *,
        principal: TelegramPrincipal,
        command: ClosedManualCommand,
        confirmation: ConsumedConfirmation,
    ) -> str:
        """Authorize, atomically consume replay keys, and delegate the closed DTOs."""
        principal_ref, chat_ref, chat_type = _principal_fields(
            principal,
            error_code="unauthorized_telegram_principal",
        )
        if (
            principal_ref != self._authorized_principal_ref
            or chat_ref != self._authorized_chat_ref
            or chat_type != "private"
        ):
            raise ManualTelegramRouterError("unauthorized_telegram_principal")

        command_principal, command_confirmation, producer = _command_authority(command)
        confirmation_ref, callback_ref = _confirmation_authority(confirmation)
        if command_principal != self._authorized_principal_ref:
            raise ManualTelegramRouterError("command_principal_mismatch")
        if command_confirmation != confirmation_ref:
            raise ManualTelegramRouterError("confirmation_mismatch")
        if not isinstance(producer, str) or str.__eq__(producer, _MANUAL_PRODUCER) is not True:
            raise ManualTelegramRouterError("manual_service_producer_required")

        return await self._manual_service.submit_confirmed(command, confirmation)

    async def prepare(
        self,
        *,
        principal: TelegramPrincipal,
        raw_text: str,
        budget: Decimal,
        telegram_receipt_ref: str | None = None,
        update_id: int | None = None,
        received_at: datetime | None = None,
        receipt: TelegramUpdateReceipt | None = None,
    ) -> object:
        """Authenticate before any parser, market, account, or persistence work."""
        ingress = self._authorize(principal)
        durable_receipt = receipt or _build_receipt(
            update_id=update_id,
            update_kind="MESSAGE",
            callback_query_ref=None,
            telegram_receipt_ref=telegram_receipt_ref,
            principal_ref=ingress.principal_ref,
            chat_ref=ingress.chat_ref,
            received_at=received_at or self._now(),
        )
        _require_receipt_identity(durable_receipt, ingress)
        prepare = _service_method(self._manual_service, "prepare")
        return await prepare(
            raw_text=raw_text,
            budget=budget,
            receipt=durable_receipt,
            ingress=ingress,
        )

    async def confirm(
        self,
        *,
        principal: TelegramPrincipal,
        preview_id: str,
        nonce: str,
        callback_query_id: str | None = None,
        telegram_receipt_ref: str | None = None,
        update_id: int | None = None,
        received_at: datetime | None = None,
        receipt: TelegramUpdateReceipt | None = None,
    ) -> object:
        """Authenticate before confirmation consumption or intent persistence."""
        ingress = self._authorize(principal)
        callback_ref = (
            _hash_raw_callback(callback_query_id)
            if callback_query_id is not None
            else confirmation_nonce_hash(nonce)
        )
        durable_receipt = receipt or _build_receipt(
            update_id=update_id,
            update_kind="CALLBACK_QUERY",
            callback_query_ref=callback_ref,
            telegram_receipt_ref=telegram_receipt_ref,
            principal_ref=ingress.principal_ref,
            chat_ref=ingress.chat_ref,
            received_at=received_at or self._now(),
            preview_id=preview_id,
        )
        _require_receipt_identity(durable_receipt, ingress)
        confirm = _service_method(self._manual_service, "confirm")
        return await confirm(
            preview_id=preview_id,
            nonce=nonce,
            receipt=durable_receipt,
            ingress=ingress,
        )

    async def next_polling_offset(self) -> int:
        """Advance only from domain-committed receipt rows."""
        method = _service_method(self._manual_service, "next_polling_offset")
        result = await method()
        if isinstance(result, bool) or not isinstance(result, int) or result < 0:
            raise ManualTelegramRouterError("durable_polling_offset_required")
        return result

    def _authorize(self, principal: TelegramPrincipal) -> ManualIngressCapability:
        principal_ref, chat_ref, chat_type = _principal_fields(
            principal,
            error_code="unauthorized_telegram_principal",
        )
        if (
            principal_ref != self._authorized_principal_ref
            or chat_ref != self._authorized_chat_ref
            or chat_type != "private"
        ):
            raise ManualTelegramRouterError("unauthorized_telegram_principal")
        return self._ingress_issuer.issue()

    def _now(self) -> datetime:
        try:
            value = self._clock()
        except Exception:
            raise ManualTelegramRouterError("utc_clock_required") from None
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None
            or value.utcoffset() != timedelta(0)
        ):
            raise ManualTelegramRouterError("utc_clock_required")
        return value


def _principal_fields(
    principal: object,
    *,
    error_code: str,
) -> tuple[str | None, str | None, str | None]:
    try:
        principal_ref = principal.principal_ref  # type: ignore[attr-defined]
        chat_ref = principal.chat_ref  # type: ignore[attr-defined]
        chat_type = principal.chat_type  # type: ignore[attr-defined]
    except Exception:
        raise ManualTelegramRouterError(error_code) from None
    if not isinstance(principal_ref, str | type(None)):
        raise ManualTelegramRouterError(error_code)
    if not isinstance(chat_ref, str | type(None)):
        raise ManualTelegramRouterError(error_code)
    if not isinstance(chat_type, str):
        raise ManualTelegramRouterError(error_code)
    return principal_ref, chat_ref, chat_type


def _command_authority(command: object) -> tuple[str, str, object]:
    try:
        principal_ref = command.principal_ref  # type: ignore[attr-defined]
        confirmation_ref = command.confirmation_ref  # type: ignore[attr-defined]
        producer = command.producer  # type: ignore[attr-defined]
    except Exception:
        raise ManualTelegramRouterError("manual_command_required") from None
    if not isinstance(principal_ref, str) or not _is_sha256_ref(confirmation_ref):
        raise ManualTelegramRouterError("manual_command_required")
    return principal_ref, confirmation_ref, producer


def _confirmation_authority(confirmation: object) -> tuple[str, str]:
    try:
        confirmation_ref = confirmation.confirmation_ref  # type: ignore[attr-defined]
        callback_ref = confirmation.callback_ref  # type: ignore[attr-defined]
        consumed_at = confirmation.consumed_at  # type: ignore[attr-defined]
    except Exception:
        raise ManualTelegramRouterError("consumed_confirmation_required") from None
    if (
        not _is_sha256_ref(confirmation_ref)
        or not _is_sha256_ref(callback_ref)
        or not isinstance(consumed_at, datetime)
        or consumed_at.tzinfo is None
        or consumed_at.utcoffset() != timedelta(0)
    ):
        raise ManualTelegramRouterError("consumed_confirmation_required")
    return confirmation_ref, callback_ref


def _is_sha256_ref(value: object) -> bool:
    return isinstance(value, str) and _SHA256_REF.fullmatch(value) is not None


def _hash_raw_callback(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ManualTelegramRouterError("callback_query_id_required")
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _build_receipt(
    *,
    update_id: int | None,
    update_kind: str,
    callback_query_ref: str | None,
    telegram_receipt_ref: str | None,
    principal_ref: str,
    chat_ref: str,
    received_at: datetime,
    preview_id: str | None = None,
) -> TelegramUpdateReceipt:
    if telegram_receipt_ref == "":
        raise ManualTelegramRouterError("telegram_receipt_ref_required")
    if telegram_receipt_ref is None:
        canonical = (
            "TELEGRAM_RECEIPT_V1|"
            + update_kind
            + "|"
            + (callback_query_ref or "")
            + "|"
            + (preview_id or "")
            + "|"
            + ("" if update_id is None else str(update_id))
        ).encode("utf-8")
        telegram_receipt_ref = (
            "sha256:" + hashlib.sha256(canonical).hexdigest()
        )
    if not _is_sha256_ref(telegram_receipt_ref):
        raise ManualTelegramRouterError("telegram_receipt_ref_required")
    if update_id is None:
        update_id = int(
            telegram_receipt_ref.removeprefix("sha256:")[:15],
            16,
        )
    try:
        return TelegramUpdateReceipt(
            update_id=update_id,
            update_kind=update_kind,
            callback_query_ref=callback_query_ref,
            telegram_receipt_ref=telegram_receipt_ref,
            principal_ref=principal_ref,
            chat_ref=chat_ref,
            received_at=received_at,
        )
    except ValueError as error:
        raise ManualTelegramRouterError(str(error)) from None


def _require_receipt_identity(
    receipt: TelegramUpdateReceipt,
    ingress: ManualIngressCapability,
) -> None:
    if (
        not isinstance(receipt, TelegramUpdateReceipt)
        or receipt.principal_ref != ingress.principal_ref
        or receipt.chat_ref != ingress.chat_ref
    ):
        raise ManualTelegramRouterError("telegram_receipt_principal_mismatch")


def _service_method(service: object, name: str) -> Callable[..., Awaitable[object]]:
    try:
        method = getattr(service, name)
    except Exception:
        raise ManualTelegramRouterError("manual_service_method_required") from None
    if not callable(method):
        raise ManualTelegramRouterError("manual_service_method_required")
    return cast(Callable[..., Awaitable[object]], method)
