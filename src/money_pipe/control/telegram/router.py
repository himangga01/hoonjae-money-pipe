"""Closed Telegram command router; it owns no exchange-write capability."""

from __future__ import annotations

from typing import Protocol

from money_pipe.audit.redaction import redact_and_hash
from money_pipe.control.telegram.commands import (
    ParsedTelegramCommand,
    TelegramCommandName,
    parse_command,
)
from money_pipe.control.telegram.models import AuthorizedTelegramUpdate, TelegramUpdateKind
from money_pipe.domain.errors import SafeDomainError


class TelegramCommandRouterError(SafeDomainError):
    """An authenticated update cannot be routed safely."""


class TelegramControlPort(Protocol):
    async def query(
        self,
        command: ParsedTelegramCommand,
        update: AuthorizedTelegramUpdate,
    ) -> object: ...

    async def stop_new_exposure(self) -> object: ...

    async def prepare(
        self,
        command: ParsedTelegramCommand,
        update: AuthorizedTelegramUpdate,
    ) -> object: ...

    async def confirm_callback(
        self,
        callback_data: str,
        update: AuthorizedTelegramUpdate,
    ) -> object: ...


class TelegramCommandRouter:
    """Classify authenticated commands and delegate to deterministic services."""

    __slots__ = ("_control",)

    def __init__(self, *, control: TelegramControlPort) -> None:
        self._control = control

    async def route(self, update: AuthorizedTelegramUpdate) -> object:
        if not isinstance(update, AuthorizedTelegramUpdate):
            raise TelegramCommandRouterError("authorized_telegram_update_required")
        if update.kind is TelegramUpdateKind.CALLBACK_QUERY:
            if update.callback_data is None:
                raise TelegramCommandRouterError("callback_data_required")
            _require_secret_safe_control_text(update.callback_data)
            return await self._control.confirm_callback(update.callback_data, update)
        if update.kind is not TelegramUpdateKind.MESSAGE or update.text is None:
            raise TelegramCommandRouterError("routable_telegram_update_required")
        _require_secret_safe_control_text(update.text)
        command = parse_command(update.text)
        if command.command_class.value == "QUERY":
            return await self._control.query(command, update)
        if command.name is TelegramCommandName.STOP and command.immediate:
            return await self._control.stop_new_exposure()
        return await self._control.prepare(command, update)


def _require_secret_safe_control_text(value: str) -> None:
    if redact_and_hash(value).redacted_canonical_text != value:
        raise TelegramCommandRouterError("secret_bearing_control_input_rejected")


__all__ = [
    "TelegramCommandRouter",
    "TelegramCommandRouterError",
    "TelegramControlPort",
]
