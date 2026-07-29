"""Telegram live-unlock preview, step-up, activation, and final send fencing."""

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.app import assemble_testnet_application
from money_pipe.control.telegram.auth import TelegramAuthenticator
from money_pipe.control.telegram.commands import (
    CommandError,
    ControlStepUpEvidence,
    DurableControlStepUpAuthority,
    create_control_step_up_evidence_pair,
)
from money_pipe.control.telegram.models import (
    AuthorizedTelegramUpdate,
    TelegramUpdate,
    TelegramUpdateKind,
)
from money_pipe.control.telegram.router import (
    LiveUnlockEvidence,
    LiveUnlockPreview,
    LiveUnlockSnapshot,
    TelegramCommandRouter,
    TelegramCommandRouterError,
    TelegramLiveUnlockWorkflow,
)
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.execution.dispatcher import Dispatcher, DispatchOutcome, SendResult
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    InMemoryOutboxRepository,
    OutboxKind,
    OutboxMessage,
    OutboxState,
)
from money_pipe.execution.pre_send import PreSendDecision, PreSendReason
from money_pipe.promotion.live_activation import (
    LiveActivationDecision,
    LiveActivationStatus,
)
from money_pipe.promotion.live_lock import LiveState
from tests.integration.test_bounded_live_activation import (
    NOW,
    _harness,
    _hash,
    _request,
)

pytestmark = pytest.mark.integration
IDENTITY_PEPPER = hashlib.sha256(
    b"telegram-live-unlock-test-fixture"
).digest()


@dataclass(slots=True)
class _Clock:
    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now


@dataclass(slots=True)
class _SnapshotReader:
    snapshot: LiveUnlockSnapshot
    calls: int = 0

    async def current(self) -> LiveUnlockSnapshot:
        self.calls += 1
        return self.snapshot


class _EvidenceStore:
    def __init__(self) -> None:
        self.values: dict[str, LiveUnlockEvidence] = {}
        self.calls = 0

    async def evidence_for(
        self,
        *,
        preview: LiveUnlockPreview,
        update: AuthorizedTelegramUpdate,
    ) -> LiveUnlockEvidence | None:
        del update
        self.calls += 1
        return self.values.get(preview.challenge_ref)


class _RecordingControlPort:
    def __init__(self) -> None:
        self.query_calls = 0
        self.prepare_calls = 0
        self.callback_calls = 0

    async def query(self, command, update):
        del command, update
        self.query_calls += 1
        return "QUERY"

    async def stop_new_exposure(self):
        return "STOPPED"

    async def prepare(self, command, update):
        del command, update
        self.prepare_calls += 1
        return "PREPARED"

    async def confirm_callback(self, callback_data, update):
        del callback_data, update
        self.callback_calls += 1
        return "CONFIRMED"


class _DurableStepUpConsumer:
    def __init__(self) -> None:
        self.consumed_challenges: set[str] = set()
        self.consumed_callbacks: set[str] = set()

    async def consume_once(
        self,
        evidence: ControlStepUpEvidence,
        *,
        callback_ref: str,
        operation: str,
    ) -> bool:
        del operation
        if (
            evidence.challenge_ref in self.consumed_challenges
            or callback_ref in self.consumed_callbacks
        ):
            return False
        self.consumed_challenges.add(evidence.challenge_ref)
        self.consumed_callbacks.add(callback_ref)
        return True


class _SequencedAuthority:
    def __init__(self, values: tuple[AuthorityEpochs, ...]) -> None:
        self.values = values
        self.calls = 0

    async def current(self) -> AuthorityEpochs:
        value = self.values[self.calls]
        self.calls += 1
        return value


@dataclass(slots=True)
class _AllowedGuard:
    now: datetime

    async def check(self, *, payload_ref, intent_id, authority) -> PreSendDecision:
        del payload_ref, intent_id, authority
        return PreSendDecision(
            True,
            PreSendReason.ALLOWED,
            _hash("f"),
            self.now,
        )


class _RecordingSender:
    def __init__(self) -> None:
        self.calls = 0

    async def send(self, message, *, payload_fingerprint, capability) -> SendResult:
        del message, payload_fingerprint, capability
        self.calls += 1
        return SendResult(external_reference="gate-order:masked")

    async def reconcile(self, message) -> tuple[SendResult, ...]:
        del message
        return ()


def _authenticator(
    *,
    user_id: int = 101,
    chat_id: int = 202,
) -> TelegramAuthenticator:
    return TelegramAuthenticator(
        authorized_user_id=user_id,
        authorized_chat_id=chat_id,
        identity_pepper=IDENTITY_PEPPER,
        identity_key_version="test-v1",
    )


def _message(
    authenticator: TelegramAuthenticator,
    text: str,
    *,
    update_id: int,
) -> AuthorizedTelegramUpdate:
    raw = TelegramUpdate(
        update_id=update_id,
        kind=TelegramUpdateKind.MESSAGE,
        user_id=101,
        chat_id=202,
        chat_type="private",
        received_at=NOW,
        text=text,
    )
    return authenticator.authorize(raw)


def _callback(
    authenticator: TelegramAuthenticator,
    preview: LiveUnlockPreview,
    *,
    update_id: int,
    callback_ref: str,
    at=NOW,
    user_id: int = 101,
    chat_id: int = 202,
) -> AuthorizedTelegramUpdate:
    raw = TelegramUpdate(
        update_id=update_id,
        kind=TelegramUpdateKind.CALLBACK_QUERY,
        user_id=user_id,
        chat_id=chat_id,
        chat_type="private",
        received_at=at,
        callback_query_id=callback_ref,
        callback_data=preview.callback_data,
    )
    return authenticator.authorize(raw)


async def test_live_unlock_journey_binds_preview_totp_activation_and_final_epochs() -> None:
    harness = _harness()
    authenticator = _authenticator()
    clock = _Clock()
    snapshot = LiveUnlockSnapshot(
        snapshot_ref=_hash("4"),
        execution_attestation_id=_hash("9"),
        live_epoch=4,
        risk_policy_epoch=2,
        incident_epoch=0,
        audit_head=_hash("5"),
        event_watermark=_hash("6"),
        bounded_exposure_usdt=Decimal("100"),
    )
    snapshots = _SnapshotReader(snapshot)
    evidence = _EvidenceStore()
    evidence_pair = create_control_step_up_evidence_pair()
    workflow = TelegramLiveUnlockWorkflow(
        snapshot_reader=snapshots,
        evidence_provider=evidence,
        activation_service=harness.service,
        clock=clock,
        step_up_authority=DurableControlStepUpAuthority(
            verifier=evidence_pair.verifier,
            consumer=_DurableStepUpConsumer(),
        ),
    )
    control = _RecordingControlPort()
    router = TelegramCommandRouter(
        control=control,
        update_verifier=authenticator.verifier,
        live_activation=harness.service,
        live_unlock=workflow,
    )

    preview = await router.route(
        _message(authenticator, "/unlock_live", update_id=1)
    )

    assert isinstance(preview, LiveUnlockPreview)
    assert preview.execution_attestation_id == _hash("9")
    assert preview.live_epoch == 4
    assert preview.risk_policy_epoch == 2
    assert len(preview.callback_data.encode("utf-8")) <= 64
    assert control.prepare_calls == 0

    clock.now = NOW + timedelta(seconds=1)
    request = _request(harness, at=clock.now)
    assert request.step_up_authorization is not None
    evidence.values[preview.challenge_ref] = LiveUnlockEvidence(
        control_step_up=evidence_pair.issuer.issue(
            challenge_ref=preview.challenge_ref,
            incident_epoch=preview.incident_epoch,
            audit_head=preview.audit_head,
            event_watermark=preview.event_watermark,
            verified_at=request.step_up_authorization.verified_at,
        ),
        activation_request=request,
    )

    foreign = _authenticator(user_id=303, chat_id=404)
    with pytest.raises(
        TelegramCommandRouterError,
        match="authorized_telegram_update_required",
    ):
        await router.route(
            _callback(
                foreign,
                preview,
                update_id=2,
                callback_ref="callback-wrong-owner",
                at=clock.now,
                user_id=303,
                chat_id=404,
            )
        )
    assert evidence.calls == 0
    assert harness.service.current_candidate is None

    activated = await router.route(
        _callback(
            authenticator,
            preview,
            update_id=3,
            callback_ref="callback-live-unlock",
            at=clock.now,
        )
    )

    assert isinstance(activated, LiveActivationDecision)
    assert activated.status is LiveActivationStatus.CANDIDATE
    assert activated.candidate is not None
    assert activated.candidate.live_authority_granted is False
    assert harness.service.live_send_count == 0
    activation_hash = activated.candidate.activation_hash

    with pytest.raises(CommandError, match="challenge_replayed"):
        await router.route(
            _callback(
                authenticator,
                preview,
                update_id=4,
                callback_ref="callback-live-unlock-replay",
                at=clock.now,
            )
        )
    assert evidence.calls == 1
    assert harness.service.current_candidate is not None
    assert harness.service.current_candidate.activation_hash == activation_hash

    stale_preview = await router.route(
        _message(authenticator, "/unlock_live", update_id=5)
    )
    assert isinstance(stale_preview, LiveUnlockPreview)
    snapshots.snapshot = replace(
        snapshot,
        snapshot_ref=_hash("7"),
        risk_policy_epoch=snapshot.risk_policy_epoch + 1,
    )
    with pytest.raises(CommandError, match="challenge_context_changed"):
        await router.route(
            _callback(
                authenticator,
                stale_preview,
                update_id=6,
                callback_ref="callback-stale-snapshot",
                at=clock.now,
            )
        )
    assert evidence.calls == 1
    assert harness.service.current_candidate is not None
    assert harness.service.current_candidate.activation_hash == activation_hash

    candidate = activated.candidate
    authority = AuthorityEpochs(
        execution_attestation_id=candidate.execution_attestation_id,
        live_epoch=candidate.live_epoch,
        risk_policy_epoch=candidate.risk_policy_epoch,
    )
    outbox = OutboxMessage.pending(
        outbox_id="018f1e2d-3c4b-7a69-8f01-000000000001",
        intent_id="018f1e2d-3c4b-7a69-8f02-000000000001",
        idempotency_key="logical:telegram-live-unlock",
        kind=OutboxKind.GATE_ORDER,
        payload_ref="payload:018f1e2d-3c4b-7a69-8f03-000000000001",
        exposure_increasing=True,
        authority=authority,
        created_at=clock.now,
        next_retry_at=clock.now,
    )
    repository = InMemoryOutboxRepository((outbox,))
    sender = _RecordingSender()
    changed = replace(authority, risk_policy_epoch=authority.risk_policy_epoch + 1)
    authority_provider = _SequencedAuthority((authority, authority, changed))
    dispatcher = Dispatcher(
        repository=repository,
        authority=authority_provider,
        pre_send_guard=_AllowedGuard(clock.now),
        sender=sender,
        owner_id="telegram-live-unlock-dispatcher",
        clock=clock,
    )

    outcome = await dispatcher.dispatch_once(capability=_mint_order_authority())

    persisted = await repository.get(outbox.outbox_id)
    assert outcome is DispatchOutcome.BLOCKED
    assert authority_provider.calls == 3
    assert sender.calls == 0
    assert persisted.state is OutboxState.POISON
    assert persisted.poison_reason == "authority_epoch_mismatch"


async def test_default_app_unlock_route_stays_locked_without_injected_evidence() -> None:
    app = assemble_testnet_application()
    control = _RecordingControlPort()
    authenticator = _authenticator()
    router = app.create_telegram_router(
        control=control,
        update_verifier=authenticator.verifier,
    )

    locked = await router.route(
        _message(authenticator, "/unlock_live", update_id=10)
    )
    callback_update = authenticator.authorize(
        TelegramUpdate(
            update_id=11,
            kind=TelegramUpdateKind.CALLBACK_QUERY,
            user_id=101,
            chat_id=202,
            chat_type="private",
            received_at=NOW,
            callback_query_id="callback-without-evidence",
            callback_data="unlock_live:" + "a" * 32,
        )
    )
    locked_callback = await router.route(
        callback_update
    )
    query = await router.route(
        _message(authenticator, "/status", update_id=12)
    )
    control_result = await router.route(
        _message(authenticator, "/resume", update_id=13)
    )

    assert isinstance(locked, LiveActivationDecision)
    assert locked.status is LiveActivationStatus.LOCKED
    assert locked.missing_evidence == ("activation_evidence_required",)
    assert isinstance(locked_callback, LiveActivationDecision)
    assert locked_callback.status is LiveActivationStatus.LOCKED
    assert app.live_lock.state is LiveState.LOCKED
    assert app.live_activation_service.current_candidate is None
    assert app.live_activation_service.live_send_count == 0
    assert app.promotion_repository.decisions == []
    assert app.automation_scheduler.active is None
    assert app.automation_scheduler.live_send_count == 0
    assert control.prepare_calls == 1
    assert control.callback_calls == 0
    assert query == "QUERY"
    assert control_result == "PREPARED"
