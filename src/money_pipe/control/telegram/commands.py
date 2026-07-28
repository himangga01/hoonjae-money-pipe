"""Deterministic Telegram command classification and one-use control challenges."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc


class CommandError(SafeDomainError):
    """A command, challenge, callback, or step-up binding is unsafe."""


class TelegramCommandName(StrEnum):
    STATUS = "status"
    BALANCE = "balance"
    ORDERS = "orders"
    POSITIONS = "positions"
    STRATEGY = "strategy"
    REPORT = "report"
    CANCEL = "cancel"
    EXIT = "exit"
    STOP = "stop"
    RESUME = "resume"
    BACKTEST = "backtest"
    UNLOCK_LIVE = "unlock_live"
    RISK = "risk"


class CommandClass(StrEnum):
    QUERY = "QUERY"
    CONTROL = "CONTROL"
    RESEARCH = "RESEARCH"


_QUERY_NAMES = {
    TelegramCommandName.STATUS,
    TelegramCommandName.BALANCE,
    TelegramCommandName.ORDERS,
    TelegramCommandName.POSITIONS,
    TelegramCommandName.STRATEGY,
    TelegramCommandName.REPORT,
}


@dataclass(frozen=True, slots=True)
class ParsedTelegramCommand:
    name: TelegramCommandName
    argument: str | None
    command_class: CommandClass
    requires_preview: bool
    requires_totp: bool
    immediate: bool


def parse_command(text: str) -> ParsedTelegramCommand:
    """Parse only the closed v1 command surface; free text belongs to US1."""
    if not isinstance(text, str):
        raise CommandError("telegram_command_required")
    parts = text.strip().split(maxsplit=1)
    if not parts or not parts[0].startswith("/") or "@" in parts[0]:
        raise CommandError("unsupported_telegram_command")
    try:
        name = TelegramCommandName(parts[0][1:].lower())
    except ValueError:
        raise CommandError("unsupported_telegram_command") from None
    argument = parts[1].strip() if len(parts) == 2 else None
    if argument == "":
        argument = None

    if name in _QUERY_NAMES:
        if argument is not None:
            raise CommandError("query_command_argument_forbidden")
        return ParsedTelegramCommand(name, None, CommandClass.QUERY, False, False, False)
    if name in {TelegramCommandName.CANCEL, TelegramCommandName.EXIT}:
        if argument is None:
            raise CommandError("control_target_required")
        return ParsedTelegramCommand(name, argument, CommandClass.CONTROL, True, False, False)
    if name is TelegramCommandName.STOP:
        if argument is None:
            return ParsedTelegramCommand(name, None, CommandClass.CONTROL, False, False, True)
        if argument.lower() != "flatten":
            raise CommandError("unsupported_stop_operation")
        return ParsedTelegramCommand(name, "flatten", CommandClass.CONTROL, True, True, False)
    if name is TelegramCommandName.RESUME:
        if argument is not None:
            raise CommandError("resume_argument_forbidden")
        return ParsedTelegramCommand(name, None, CommandClass.CONTROL, True, True, False)
    if name is TelegramCommandName.UNLOCK_LIVE:
        if argument is not None:
            raise CommandError("unlock_argument_forbidden")
        return ParsedTelegramCommand(name, None, CommandClass.CONTROL, True, True, False)
    if name is TelegramCommandName.RISK:
        if argument is None or argument.lower() != "increase":
            raise CommandError("risk_increase_operation_required")
        return ParsedTelegramCommand(name, "increase", CommandClass.CONTROL, True, True, False)
    if name is TelegramCommandName.BACKTEST:
        if argument is None:
            raise CommandError("backtest_target_required")
        return ParsedTelegramCommand(name, argument, CommandClass.RESEARCH, True, False, False)
    raise CommandError("unsupported_telegram_command")


@dataclass(frozen=True, slots=True)
class ControlStepUpEvidence:
    """Independent factor bound to recovery/audit context, without a TOTP code."""

    challenge_ref: str
    incident_epoch: int
    audit_head: str
    event_watermark: str
    verified_at: datetime

    def __post_init__(self) -> None:
        if not all(
            is_canonical_sha256_reference(value)
            for value in (self.challenge_ref, self.audit_head, self.event_watermark)
        ):
            raise CommandError("canonical_step_up_evidence_required")
        if (
            isinstance(self.incident_epoch, bool)
            or not isinstance(self.incident_epoch, int)
            or self.incident_epoch < 0
        ):
            raise CommandError("nonnegative_incident_epoch_required")
        try:
            ensure_utc(self.verified_at)
        except TypeError, ValueError:
            raise CommandError("utc_step_up_time_required") from None


@dataclass(frozen=True, slots=True)
class CommandChallenge:
    challenge_ref: str
    command: ParsedTelegramCommand
    target_ref: str
    quantity: Decimal
    environment: str
    impact: str
    snapshot_ref: str
    incident_epoch: int
    audit_head: str
    event_watermark: str
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ConfirmedCommand:
    challenge_ref: str
    command: ParsedTelegramCommand
    target_ref: str
    quantity: Decimal
    environment: str
    impact: str
    snapshot_ref: str
    incident_epoch: int
    callback_ref: str
    confirmed_at: datetime


class CommandChallengeBook:
    """Issue and consume preview callbacks once under current authority context."""

    TTL = timedelta(seconds=60)

    __slots__ = ("_callbacks", "_challenges", "_clock", "_consumed", "_sequence")

    def __init__(self, *, clock) -> None:
        self._clock = clock
        self._sequence = 0
        self._challenges: dict[str, CommandChallenge] = {}
        self._consumed: set[str] = set()
        self._callbacks: set[str] = set()

    def issue(
        self,
        *,
        command: ParsedTelegramCommand,
        target_ref: str,
        quantity: Decimal,
        environment: str,
        impact: str,
        snapshot_ref: str,
        incident_epoch: int,
        audit_head: str,
        event_watermark: str,
    ) -> CommandChallenge:
        if not isinstance(command, ParsedTelegramCommand) or not command.requires_preview:
            raise CommandError("preview_command_required")
        if (
            not isinstance(target_ref, str)
            or not target_ref
            or not isinstance(impact, str)
            or not impact
            or environment not in {"TESTNET", "LIVE"}
        ):
            raise CommandError("canonical_command_preview_required")
        _nonnegative_decimal(quantity)
        if not all(
            is_canonical_sha256_reference(value)
            for value in (snapshot_ref, audit_head, event_watermark)
        ):
            raise CommandError("canonical_command_context_required")
        if (
            isinstance(incident_epoch, bool)
            or not isinstance(incident_epoch, int)
            or incident_epoch < 0
        ):
            raise CommandError("nonnegative_incident_epoch_required")
        issued_at = ensure_utc(self._clock())
        self._sequence += 1
        material = "|".join(
            (
                "CONTROL_CHALLENGE_V1",
                command.name.value,
                target_ref,
                str(quantity),
                environment,
                impact,
                snapshot_ref,
                str(incident_epoch),
                audit_head,
                event_watermark,
                issued_at.isoformat(),
                str(self._sequence),
            )
        ).encode("utf-8")
        challenge_ref = "sha256:" + hashlib.sha256(material).hexdigest()
        challenge = CommandChallenge(
            challenge_ref=challenge_ref,
            command=command,
            target_ref=target_ref,
            quantity=quantity,
            environment=environment,
            impact=impact,
            snapshot_ref=snapshot_ref,
            incident_epoch=incident_epoch,
            audit_head=audit_head,
            event_watermark=event_watermark,
            issued_at=issued_at,
            expires_at=issued_at + self.TTL,
        )
        self._challenges[challenge_ref] = challenge
        return challenge

    def consume(
        self,
        challenge_ref: str,
        *,
        callback_ref: str,
        now: datetime,
        current_snapshot_ref: str,
        current_incident_epoch: int,
        step_up: ControlStepUpEvidence | None = None,
    ) -> ConfirmedCommand:
        challenge = self._challenges.get(challenge_ref)
        if challenge is None:
            raise CommandError("challenge_not_found")
        if challenge_ref in self._consumed:
            raise CommandError("challenge_replayed")
        if not isinstance(callback_ref, str) or not callback_ref:
            raise CommandError("callback_ref_required")
        if callback_ref in self._callbacks:
            raise CommandError("callback_replayed")
        current = ensure_utc(now)
        if current >= challenge.expires_at:
            raise CommandError("challenge_expired")
        if (
            current_snapshot_ref != challenge.snapshot_ref
            or current_incident_epoch != challenge.incident_epoch
        ):
            raise CommandError("challenge_context_changed")
        if challenge.command.requires_totp:
            if step_up is None:
                raise CommandError("step_up_required")
            if (
                step_up.challenge_ref != challenge.challenge_ref
                or step_up.incident_epoch != challenge.incident_epoch
                or step_up.audit_head != challenge.audit_head
                or step_up.event_watermark != challenge.event_watermark
                or step_up.verified_at < challenge.issued_at
                or step_up.verified_at >= challenge.expires_at
                or step_up.verified_at > current
            ):
                raise CommandError("step_up_binding_mismatch")
        self._consumed.add(challenge_ref)
        self._callbacks.add(callback_ref)
        return ConfirmedCommand(
            challenge_ref=challenge.challenge_ref,
            command=challenge.command,
            target_ref=challenge.target_ref,
            quantity=challenge.quantity,
            environment=challenge.environment,
            impact=challenge.impact,
            snapshot_ref=challenge.snapshot_ref,
            incident_epoch=challenge.incident_epoch,
            callback_ref=callback_ref,
            confirmed_at=current,
        )


def _nonnegative_decimal(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise CommandError("nonnegative_command_quantity_required")


__all__ = [
    "CommandChallenge",
    "CommandChallengeBook",
    "CommandClass",
    "CommandError",
    "ConfirmedCommand",
    "ControlStepUpEvidence",
    "ParsedTelegramCommand",
    "TelegramCommandName",
    "parse_command",
]
