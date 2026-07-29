"""Closed Telegram command router; it owns no exchange-write capability."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from money_pipe.audit.redaction import redact_and_hash
from money_pipe.config import is_canonical_sha256_reference
from money_pipe.control.telegram.commands import (
    CommandChallenge,
    CommandChallengeBook,
    CommandError,
    ControlStepUpEvidence,
    DurableControlStepUpAuthority,
    ParsedTelegramCommand,
    TelegramCommandName,
    parse_command,
)
from money_pipe.control.telegram.models import (
    AuthorizedTelegramUpdate,
    AuthorizedTelegramUpdateVerifier,
    TelegramModelError,
    TelegramUpdateKind,
    require_authorized_telegram_update,
)
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc
from money_pipe.promotion.live_activation import (
    BoundedLiveActivationRequest,
    LiveActivationDecision,
    LiveActivationService,
    LiveActivationStatus,
)
from money_pipe.promotion.step_up import StepUpOperation

_LIVE_UNLOCK_CALLBACK_PREFIX = "unlock_live:"
_LIVE_UNLOCK_CALLBACK_TOKEN = re.compile(r"[0-9a-f]{32,48}\Z")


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


@dataclass(frozen=True, slots=True)
class LiveUnlockSnapshot:
    """Authoritative state bound to one bounded-live preview."""

    snapshot_ref: str
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    incident_epoch: int
    audit_head: str
    event_watermark: str
    bounded_exposure_usdt: Decimal
    environment: str = "LIVE"

    def __post_init__(self) -> None:
        if not all(
            is_canonical_sha256_reference(value)
            for value in (
                self.snapshot_ref,
                self.execution_attestation_id,
                self.audit_head,
                self.event_watermark,
            )
        ):
            raise TelegramCommandRouterError("canonical_live_unlock_snapshot_required")
        for epoch in (
            self.live_epoch,
            self.risk_policy_epoch,
            self.incident_epoch,
        ):
            if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
                raise TelegramCommandRouterError(
                    "nonnegative_live_unlock_epoch_required"
                )
        if (
            not isinstance(self.bounded_exposure_usdt, Decimal)
            or not self.bounded_exposure_usdt.is_finite()
            or self.bounded_exposure_usdt <= 0
        ):
            raise TelegramCommandRouterError("bounded_live_exposure_required")
        if self.environment != "LIVE":
            raise TelegramCommandRouterError("live_unlock_environment_required")


@dataclass(frozen=True, slots=True)
class LiveUnlockPreview:
    """Secret-free callback preview bound to an authoritative snapshot."""

    challenge_ref: str
    callback_data: str
    snapshot_ref: str
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    incident_epoch: int
    audit_head: str
    event_watermark: str
    bounded_exposure_usdt: Decimal
    expires_at: datetime
    status: str = "PREVIEW"


@dataclass(frozen=True, slots=True)
class LiveUnlockEvidence:
    """Independent step-up receipt and complete activation evidence."""

    control_step_up: ControlStepUpEvidence
    activation_request: BoundedLiveActivationRequest


class LiveUnlockSnapshotReader(Protocol):
    async def current(self) -> LiveUnlockSnapshot: ...


class LiveUnlockEvidenceProvider(Protocol):
    async def evidence_for(
        self,
        *,
        preview: LiveUnlockPreview,
        update: AuthorizedTelegramUpdate,
    ) -> LiveUnlockEvidence | None: ...


@dataclass(frozen=True, slots=True)
class _PendingLiveUnlock:
    challenge: CommandChallenge
    preview: LiveUnlockPreview
    snapshot: LiveUnlockSnapshot
    principal_ref: str
    chat_ref: str


class TelegramLiveUnlockWorkflow:
    """One-use preview and independent step-up bridge into live activation."""

    __slots__ = (
        "_activation",
        "_book",
        "_clock",
        "_completed_callbacks",
        "_completed_challenges",
        "_evidence",
        "_lock",
        "_pending",
        "_snapshots",
        "_step_up_authority",
    )

    def __init__(
        self,
        *,
        snapshot_reader: LiveUnlockSnapshotReader,
        evidence_provider: LiveUnlockEvidenceProvider,
        activation_service: LiveActivationService,
        clock: Callable[[], datetime],
        step_up_authority: DurableControlStepUpAuthority | None = None,
    ) -> None:
        self._snapshots = snapshot_reader
        self._evidence = evidence_provider
        self._activation = activation_service
        self._clock = clock
        self._step_up_authority = step_up_authority
        self._book = CommandChallengeBook(clock=clock)
        self._pending: dict[str, _PendingLiveUnlock] = {}
        self._completed_challenges: set[str] = set()
        self._completed_callbacks: set[str] = set()
        self._lock = asyncio.Lock()

    async def prepare(
        self,
        command: ParsedTelegramCommand,
        update: AuthorizedTelegramUpdate,
    ) -> LiveUnlockPreview:
        if command.name is not TelegramCommandName.UNLOCK_LIVE:
            raise TelegramCommandRouterError("live_unlock_command_required")
        snapshot = await self._snapshots.current()
        if not isinstance(snapshot, LiveUnlockSnapshot):
            raise TelegramCommandRouterError("live_unlock_snapshot_required")
        challenge = self._book.issue(
            command=command,
            target_ref=snapshot.execution_attestation_id,
            quantity=snapshot.bounded_exposure_usdt,
            environment=snapshot.environment,
            impact="bounded_live_candidate_only",
            snapshot_ref=snapshot.snapshot_ref,
            incident_epoch=snapshot.incident_epoch,
            audit_head=snapshot.audit_head,
            event_watermark=snapshot.event_watermark,
        )
        callback_token = hashlib.sha256(
            f"LIVE_UNLOCK_CALLBACK_V1|{challenge.challenge_ref}".encode("ascii")
        ).hexdigest()[:40]
        preview = LiveUnlockPreview(
            challenge_ref=challenge.challenge_ref,
            callback_data=f"{_LIVE_UNLOCK_CALLBACK_PREFIX}{callback_token}",
            snapshot_ref=snapshot.snapshot_ref,
            execution_attestation_id=snapshot.execution_attestation_id,
            live_epoch=snapshot.live_epoch,
            risk_policy_epoch=snapshot.risk_policy_epoch,
            incident_epoch=snapshot.incident_epoch,
            audit_head=snapshot.audit_head,
            event_watermark=snapshot.event_watermark,
            bounded_exposure_usdt=snapshot.bounded_exposure_usdt,
            expires_at=challenge.expires_at,
        )
        async with self._lock:
            if callback_token in self._pending:
                raise TelegramCommandRouterError("live_unlock_callback_collision")
            self._pending[callback_token] = _PendingLiveUnlock(
                challenge=challenge,
                preview=preview,
                snapshot=snapshot,
                principal_ref=update.principal_ref,
                chat_ref=update.chat_ref,
            )
        return preview

    async def confirm(
        self,
        callback_data: str,
        update: AuthorizedTelegramUpdate,
    ) -> LiveActivationDecision:
        callback_token = _parse_live_unlock_callback(callback_data)
        callback_ref = update.callback_query_id
        if not isinstance(callback_ref, str) or not callback_ref:
            raise TelegramCommandRouterError("callback_query_id_required")

        async with self._lock:
            pending = self._pending.get(callback_token)
            if pending is None:
                raise CommandError("challenge_not_found")
            challenge = pending.challenge
            if challenge.challenge_ref in self._completed_challenges:
                raise CommandError("challenge_replayed")
            if callback_ref in self._completed_callbacks:
                raise CommandError("callback_replayed")
            if (
                update.principal_ref != pending.principal_ref
                or update.chat_ref != pending.chat_ref
            ):
                raise CommandError("challenge_owner_mismatch")

            now = ensure_utc(self._clock())
            if now >= challenge.expires_at:
                raise CommandError("challenge_expired")
            current_snapshot = await self._snapshots.current()
            if current_snapshot != pending.snapshot:
                raise CommandError("challenge_context_changed")

            evidence = await self._evidence.evidence_for(
                preview=pending.preview,
                update=update,
            )
            if evidence is None:
                return self._activation.request_candidate(None, now=now)
            if not _activation_request_matches_snapshot(
                evidence,
                snapshot=pending.snapshot,
            ):
                return LiveActivationDecision(
                    status=LiveActivationStatus.LOCKED,
                    candidate=None,
                    missing_evidence=("live_unlock_snapshot_binding_mismatch",),
                )

            authority = self._step_up_authority
            if authority is None:
                current_candidate = self._activation.current_candidate
                return LiveActivationDecision(
                    status=(
                        LiveActivationStatus.CANDIDATE
                        if current_candidate is not None
                        else LiveActivationStatus.LOCKED
                    ),
                    candidate=current_candidate,
                    missing_evidence=("durable_control_step_up_required",),
                )
            await authority.verify_and_consume(
                evidence.control_step_up,
                challenge_ref=challenge.challenge_ref,
                incident_epoch=challenge.incident_epoch,
                audit_head=challenge.audit_head,
                event_watermark=challenge.event_watermark,
                issued_at=challenge.issued_at,
                expires_at=challenge.expires_at,
                now=now,
                callback_ref=callback_ref,
                operation="LIVE_UNLOCK",
            )
            self._book.consume(
                challenge.challenge_ref,
                callback_ref=callback_ref,
                now=now,
                current_snapshot_ref=current_snapshot.snapshot_ref,
                current_incident_epoch=current_snapshot.incident_epoch,
                step_up=evidence.control_step_up,
            )
            self._completed_challenges.add(challenge.challenge_ref)
            self._completed_callbacks.add(callback_ref)
            return self._activation.request_candidate(
                evidence.activation_request,
                now=now,
            )


class TelegramCommandRouter:
    """Classify authenticated commands and delegate to deterministic services."""

    __slots__ = (
        "_control",
        "_live_activation",
        "_live_unlock",
        "_update_verifier",
    )

    def __init__(
        self,
        *,
        control: TelegramControlPort,
        update_verifier: AuthorizedTelegramUpdateVerifier | None = None,
        live_activation: LiveActivationService | None = None,
        live_unlock: TelegramLiveUnlockWorkflow | None = None,
    ) -> None:
        if not isinstance(update_verifier, AuthorizedTelegramUpdateVerifier):
            raise TelegramCommandRouterError(
                "authorized_telegram_verifier_required"
            )
        self._control = control
        self._update_verifier = update_verifier
        self._live_activation = live_activation
        self._live_unlock = live_unlock

    async def route(self, update: AuthorizedTelegramUpdate) -> object:
        try:
            update = require_authorized_telegram_update(
                update,
                verifier=self._update_verifier,
            )
        except TelegramModelError:
            raise TelegramCommandRouterError("authorized_telegram_update_required")
        if update.kind is TelegramUpdateKind.CALLBACK_QUERY:
            if update.callback_data is None:
                raise TelegramCommandRouterError("callback_data_required")
            _require_secret_safe_control_text(update.callback_data)
            if update.callback_data.startswith(_LIVE_UNLOCK_CALLBACK_PREFIX):
                if self._live_unlock is not None:
                    return await self._live_unlock.confirm(update.callback_data, update)
                return _locked_live_activation(
                    self._live_activation,
                    now=update.received_at,
                )
            return await self._control.confirm_callback(update.callback_data, update)
        if update.kind is not TelegramUpdateKind.MESSAGE or update.text is None:
            raise TelegramCommandRouterError("routable_telegram_update_required")
        _require_secret_safe_control_text(update.text)
        command = parse_command(update.text)
        if command.name is TelegramCommandName.UNLOCK_LIVE:
            if self._live_unlock is not None:
                return await self._live_unlock.prepare(command, update)
            return _locked_live_activation(
                self._live_activation,
                now=update.received_at,
            )
        if command.command_class.value == "QUERY":
            return await self._control.query(command, update)
        if command.name is TelegramCommandName.STOP and command.immediate:
            return await self._control.stop_new_exposure()
        return await self._control.prepare(command, update)


def _require_secret_safe_control_text(value: str) -> None:
    if redact_and_hash(value).redacted_canonical_text != value:
        raise TelegramCommandRouterError("secret_bearing_control_input_rejected")


def _parse_live_unlock_callback(callback_data: str) -> str:
    callback_token = callback_data.removeprefix(_LIVE_UNLOCK_CALLBACK_PREFIX)
    if _LIVE_UNLOCK_CALLBACK_TOKEN.fullmatch(callback_token) is None:
        raise CommandError("invalid_live_unlock_callback")
    return callback_token


def _locked_live_activation(
    service: LiveActivationService | None,
    *,
    now: datetime,
) -> LiveActivationDecision:
    if service is not None:
        return service.request_candidate(None, now=now)
    return LiveActivationDecision(
        status=LiveActivationStatus.LOCKED,
        candidate=None,
        missing_evidence=("activation_evidence_required",),
    )


def _activation_request_matches_snapshot(
    evidence: LiveUnlockEvidence,
    *,
    snapshot: LiveUnlockSnapshot,
) -> bool:
    if not isinstance(evidence, LiveUnlockEvidence):
        return False
    request = evidence.activation_request
    decision = request.promotion_decision
    target = request.step_up_target
    authorization = request.step_up_authorization
    return (
        decision is not None
        and target is not None
        and authorization is not None
        and target.operation is StepUpOperation.LIVE_UNLOCK
        and authorization.operation is StepUpOperation.LIVE_UNLOCK
        and decision.execution_attestation_id == snapshot.execution_attestation_id
        and decision.live_epoch == snapshot.live_epoch
        and decision.risk_policy_epoch == snapshot.risk_policy_epoch
        and target.execution_attestation_id == snapshot.execution_attestation_id
        and target.live_epoch == snapshot.live_epoch
        and target.risk_policy_epoch == snapshot.risk_policy_epoch
        and request.bounded_exposure_usdt == snapshot.bounded_exposure_usdt
        and target.requested_exposure_usdt == snapshot.bounded_exposure_usdt
        and authorization.target_hash == target.target_hash
        and authorization.verified_at == evidence.control_step_up.verified_at
    )


__all__ = [
    "LiveUnlockEvidence",
    "LiveUnlockEvidenceProvider",
    "LiveUnlockPreview",
    "LiveUnlockSnapshot",
    "LiveUnlockSnapshotReader",
    "TelegramCommandRouter",
    "TelegramCommandRouterError",
    "TelegramControlPort",
    "TelegramLiveUnlockWorkflow",
]
