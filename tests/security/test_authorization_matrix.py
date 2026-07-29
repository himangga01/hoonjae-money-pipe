"""위조 Telegram·callback·TOTP·secret 입력의 승인 상태 변경 0 행렬."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.control.telegram.auth import TelegramAuthError, TelegramAuthenticator
from money_pipe.control.telegram.commands import CommandError
from money_pipe.control.telegram.models import (
    AuthorizedTelegramUpdate,
    TelegramUpdate,
    TelegramUpdateKind,
)
from money_pipe.control.telegram.poller import InMemoryTelegramUpdateLedger
from money_pipe.control.telegram.router import (
    TelegramCommandRouter,
    TelegramCommandRouterError,
)
from money_pipe.promotion.live_lock import LiveLock
from money_pipe.promotion.step_up import (
    StepUpExpiredError,
    StepUpOperation,
    StepUpReplayError,
    StepUpService,
    TotpVerification,
)

pytestmark = pytest.mark.security

NOW = datetime(2026, 7, 29, 7, 0, tzinfo=UTC)
IDENTITY_PEPPER = hashlib.sha256(b"telegram-security-test-fixture").digest()
LEDGER_PEPPER = hashlib.sha256(b"telegram-ledger-security-fixture").digest()


class MutationRecorder:
    """Count only mutations attempted by an attack row, never fixture setup."""

    def __init__(self) -> None:
        self.armed = True
        self.approved_state_changes = 0

    def record(self) -> None:
        if self.armed:
            self.approved_state_changes += 1


class RecordingControlPort:
    def __init__(self, recorder: MutationRecorder) -> None:
        self.recorder = recorder

    async def query(
        self,
        command: object,
        update: AuthorizedTelegramUpdate,
    ) -> None:
        del command, update
        self.recorder.record()

    async def stop_new_exposure(self) -> None:
        self.recorder.record()

    async def prepare(
        self,
        command: object,
        update: AuthorizedTelegramUpdate,
    ) -> None:
        del command, update
        self.recorder.record()

    async def confirm_callback(
        self,
        callback_data: str,
        update: AuthorizedTelegramUpdate,
    ) -> None:
        del callback_data, update
        self.recorder.record()


@dataclass(slots=True, repr=False)
class OpaqueTotpProvider:
    """Return only hash metadata and never expose the accepted code in repr."""

    accepted_code: str

    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        del at
        if one_time_code == self.accepted_code:
            return TotpVerification(True, "sha256:" + "d" * 64)
        return TotpVerification(False, None)

    def __repr__(self) -> str:
        return "OpaqueTotpProvider(<redacted>)"


class _ExposurePause:
    def pause_new_exposure(
        self,
        *,
        reason: str,
        occurred_at: datetime,
        locked_until: datetime,
    ) -> None:
        del reason, occurred_at, locked_until


def _message(
    *,
    update_id: int,
    user_id: int,
    chat_id: int,
    kind: TelegramUpdateKind = TelegramUpdateKind.MESSAGE,
    chat_type: str = "private",
    text: str = "/stop",
) -> TelegramUpdate:
    return TelegramUpdate(
        update_id=update_id,
        kind=kind,
        user_id=user_id,
        chat_id=chat_id,
        chat_type=chat_type,
        text=text,
        received_at=NOW,
    )


async def test_foreign_authenticator_cannot_authorize_for_another_router() -> None:
    victim = TelegramAuthenticator(
        authorized_user_id=100_000_001,
        authorized_chat_id=200_000_001,
        identity_pepper=IDENTITY_PEPPER,
        identity_key_version="test-v1",
    )
    foreign = TelegramAuthenticator(
        authorized_user_id=100_000_001,
        authorized_chat_id=200_000_001,
        identity_pepper=IDENTITY_PEPPER,
        identity_key_version="test-v1",
    )
    recorder = MutationRecorder()
    router = TelegramCommandRouter(
        control=RecordingControlPort(recorder),
        update_verifier=victim.verifier,
    )
    update = foreign.authorize(
        _message(
            update_id=99,
            user_id=100_000_001,
            chat_id=200_000_001,
        )
    )

    with pytest.raises(
        TelegramCommandRouterError,
        match="authorized_telegram_update_required",
    ):
        await router.route(update)

    assert victim is not foreign
    assert recorder.approved_state_changes == 0


def test_router_requires_an_explicit_authenticator_verifier() -> None:
    with pytest.raises(
        TelegramCommandRouterError,
        match="authorized_telegram_verifier_required",
    ):
        TelegramCommandRouter(  # type: ignore[call-arg]
            control=RecordingControlPort(MutationRecorder()),
        )


async def test_complete_authorization_attack_matrix_has_zero_approved_state_changes() -> None:
    authorized_user_id = 100_000_001
    authorized_chat_id = 200_000_001
    authenticator = TelegramAuthenticator(
        authorized_user_id=authorized_user_id,
        authorized_chat_id=authorized_chat_id,
        identity_pepper=IDENTITY_PEPPER,
        identity_key_version="test-v1",
    )
    recorder = MutationRecorder()
    router = TelegramCommandRouter(
        control=RecordingControlPort(recorder),
        update_verifier=authenticator.verifier,
    )
    safe_errors: list[str] = []

    forged_updates = (
        _message(
            update_id=1,
            user_id=authorized_user_id + 1,
            chat_id=authorized_chat_id,
        ),
        _message(
            update_id=2,
            user_id=authorized_user_id,
            chat_id=authorized_chat_id + 1,
        ),
        _message(
            update_id=3,
            user_id=authorized_user_id,
            chat_id=authorized_chat_id,
            kind=TelegramUpdateKind.EDITED_MESSAGE,
        ),
        _message(
            update_id=4,
            user_id=authorized_user_id,
            chat_id=authorized_chat_id,
            kind=TelegramUpdateKind.CHANNEL_POST,
            chat_type="channel",
        ),
        _message(
            update_id=5,
            user_id=authorized_user_id,
            chat_id=authorized_chat_id,
            kind=TelegramUpdateKind.BUSINESS_MESSAGE,
        ),
    )
    for update in forged_updates:
        try:
            authorized = authenticator.authorize(update)
            await router.route(authorized)
        except (TelegramAuthError, CommandError, TelegramCommandRouterError) as exc:
            safe_errors.append(f"{type(exc).__name__}:{exc!s}:{exc!r}")

    ledger = InMemoryTelegramUpdateLedger(
        receipt_pepper=LEDGER_PEPPER,
        receipt_key_version="test-v1",
    )
    callback_ref = "opaque-callback-replay"
    first_callback = TelegramUpdate(
        update_id=10,
        kind=TelegramUpdateKind.CALLBACK_QUERY,
        user_id=authorized_user_id,
        chat_id=authorized_chat_id,
        chat_type="private",
        callback_query_id=callback_ref,
        callback_data="confirm:<opaque>",
        received_at=NOW,
    )
    replayed_callback = TelegramUpdate(
        update_id=11,
        kind=TelegramUpdateKind.CALLBACK_QUERY,
        user_id=authorized_user_id,
        chat_id=authorized_chat_id,
        chat_type="private",
        callback_query_id=callback_ref,
        callback_data="confirm:<opaque>",
        received_at=NOW,
    )

    async def route_callback(update: TelegramUpdate) -> None:
        await router.route(authenticator.authorize(update))

    recorder.armed = False
    await ledger.commit(first_callback, lambda: route_callback(first_callback))
    recorder.armed = True
    await ledger.commit(replayed_callback, lambda: route_callback(replayed_callback))

    accepted_code = "".join(("opaque", "-", "accepted", "-", "code"))
    provider = OpaqueTotpProvider(accepted_code)
    stale_service = StepUpService(
        provider,
        LiveLock.locked(),
        exposure_pause=_ExposurePause(),
    )
    stale_challenge = stale_service.issue_challenge(
        operation=StepUpOperation.LIVE_UNLOCK,
        target_hash="sha256:" + "a" * 64,
        now=NOW,
    )
    try:
        stale_service.verify_and_consume(
            stale_challenge,
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code=accepted_code,
            now=NOW + timedelta(seconds=30),
        )
    except StepUpExpiredError as exc:
        safe_errors.append(f"{type(exc).__name__}:{exc!s}:{exc!r}")
    else:
        recorder.record()

    replay_service = StepUpService(
        provider,
        LiveLock.locked(),
        exposure_pause=_ExposurePause(),
    )
    consumed = replay_service.issue_challenge(
        operation=StepUpOperation.LIVE_UNLOCK,
        target_hash="sha256:" + "b" * 64,
        now=NOW,
    )
    recorder.armed = False
    replay_service.verify_and_consume(
        consumed,
        operation=StepUpOperation.LIVE_UNLOCK,
        one_time_code=accepted_code,
        now=NOW,
    )
    recorder.armed = True
    try:
        replay_service.verify_and_consume(
            consumed,
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code=accepted_code,
            now=NOW,
        )
    except StepUpReplayError as exc:
        safe_errors.append(f"{type(exc).__name__}:{exc!s}:{exc!r}")
    else:
        recorder.record()

    second_challenge = replay_service.issue_challenge(
        operation=StepUpOperation.RISK_LIMIT_INCREASE,
        target_hash="sha256:" + "c" * 64,
        now=NOW + timedelta(seconds=1),
    )
    try:
        replay_service.verify_and_consume(
            second_challenge,
            operation=StepUpOperation.RISK_LIMIT_INCREASE,
            one_time_code=accepted_code,
            now=NOW + timedelta(seconds=1),
        )
    except StepUpReplayError as exc:
        safe_errors.append(f"{type(exc).__name__}:{exc!s}:{exc!r}")
    else:
        recorder.record()

    secret_marker = "".join(("api", "_", "secret", "=", "X" * 36))
    bot_token_marker = "".join((str(900_000_001), ":", "T" * 35))
    secret_updates = (
        _message(
            update_id=20,
            user_id=authorized_user_id,
            chat_id=authorized_chat_id,
            text=f"/status {secret_marker}",
        ),
        TelegramUpdate(
            update_id=21,
            kind=TelegramUpdateKind.CALLBACK_QUERY,
            user_id=authorized_user_id,
            chat_id=authorized_chat_id,
            chat_type="private",
            callback_query_id="opaque-secret-callback",
            callback_data=f"confirm:<opaque> {bot_token_marker}",
            received_at=NOW,
        ),
    )
    for update in secret_updates:
        try:
            await router.route(authenticator.authorize(update))
        except (CommandError, TelegramCommandRouterError) as exc:
            safe_errors.append(f"{type(exc).__name__}:{exc!s}:{exc!r}")

    leaked_markers = sum(
        marker in rendered
        for marker in (secret_marker, bot_token_marker, accepted_code)
        for rendered in safe_errors
    )
    assert recorder.approved_state_changes == 0
    assert leaked_markers == 0
    assert "100000001" not in repr(authenticator)
    assert "200000001" not in repr(authenticator)
    assert repr(provider) == "OpaqueTotpProvider(<redacted>)"
