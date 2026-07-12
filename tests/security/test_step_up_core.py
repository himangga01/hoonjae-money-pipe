"""Vault-backed step-up boundary, expiry, replay, and lockout tests."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from money_pipe.promotion.live_lock import LiveLock, LiveState
from money_pipe.promotion.step_up import (
    InMemoryStepUpStateStore,
    NewExposurePausedError,
    StepUpChallenge,
    StepUpExpiredError,
    StepUpLockedError,
    StepUpOperation,
    StepUpOperationMismatchError,
    StepUpRecoveryAction,
    StepUpReplayError,
    StepUpService,
    StepUpVerificationError,
    TotpVerification,
)

pytestmark = pytest.mark.security

NOW = datetime(2026, 7, 12, 12, 0, tzinfo=UTC)
TARGET_HASH = f"sha256:{'a' * 64}"
TIME_STEP_HASH = f"sha256:{'b' * 64}"


@dataclass(slots=True)
class FakeTotpProvider:
    """Return synthetic verification metadata without a TOTP secret."""

    accepted_code: str = "synthetic-valid-code"
    time_step_hash: str = TIME_STEP_HASH

    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        del at
        if one_time_code == self.accepted_code:
            return TotpVerification(accepted=True, time_step_hash=self.time_step_hash)
        return TotpVerification(accepted=False, time_step_hash=None)


class UnavailableTotpProvider:
    """Represent a vault boundary failure without carrying secret material."""

    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        del one_time_code, at
        raise RuntimeError("synthetic-provider-unavailable")


@dataclass(slots=True)
class BarrierTotpProvider:
    """Synchronize two valid provider results for an atomic-consume test."""

    barrier: Barrier

    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        del one_time_code, at
        self.barrier.wait(timeout=5)
        return TotpVerification(accepted=True, time_step_hash=TIME_STEP_HASH)


def _service(
    provider: FakeTotpProvider | None = None,
    lock: LiveLock | None = None,
    state_store: InMemoryStepUpStateStore | None = None,
) -> StepUpService:
    return StepUpService(
        provider or FakeTotpProvider(),
        lock or LiveLock.locked(),
        state_store=state_store or InMemoryStepUpStateStore(),
    )


def _challenge(
    service: StepUpService,
    *,
    now: datetime = NOW,
    operation: StepUpOperation = StepUpOperation.LIVE_UNLOCK,
):
    return service.issue_challenge(
        operation=operation,
        target_hash=TARGET_HASH,
        now=now,
    )


def test_step_up_challenge_is_valid_for_less_than_thirty_seconds() -> None:
    service = _service()
    challenge = _challenge(service)

    authorization = service.verify_and_consume(
        challenge,
        operation=StepUpOperation.LIVE_UNLOCK,
        one_time_code="synthetic-valid-code",
        now=NOW + timedelta(seconds=29, milliseconds=999),
    )

    assert authorization.operation is StepUpOperation.LIVE_UNLOCK


def test_step_up_challenge_expires_at_thirty_seconds() -> None:
    service = _service()
    challenge = _challenge(service)

    with pytest.raises(StepUpExpiredError, match="challenge_expired"):
        service.verify_and_consume(
            challenge,
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code="synthetic-valid-code",
            now=NOW + timedelta(seconds=30),
        )


def test_step_up_rejects_an_operation_other_than_the_challenge_operation() -> None:
    service = _service()
    challenge = _challenge(service)

    with pytest.raises(StepUpOperationMismatchError, match="operation_mismatch"):
        service.verify_and_consume(
            challenge,
            operation=StepUpOperation.RISK_LIMIT_INCREASE,
            one_time_code="synthetic-valid-code",
            now=NOW,
        )


def test_consumed_challenge_cannot_be_reused() -> None:
    service = _service()
    challenge = _challenge(service)
    service.verify_and_consume(
        challenge,
        operation=StepUpOperation.LIVE_UNLOCK,
        one_time_code="synthetic-valid-code",
        now=NOW,
    )

    with pytest.raises(StepUpReplayError, match="challenge_replayed"):
        service.verify_and_consume(
            challenge,
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code="synthetic-valid-code",
            now=NOW,
        )


def test_consumed_totp_time_step_cannot_authorize_a_second_challenge() -> None:
    service = _service()
    first = _challenge(service)
    second = _challenge(
        service,
        now=NOW + timedelta(seconds=1),
        operation=StepUpOperation.RISK_LIMIT_INCREASE,
    )
    service.verify_and_consume(
        first,
        operation=StepUpOperation.LIVE_UNLOCK,
        one_time_code="synthetic-valid-code",
        now=NOW,
    )

    with pytest.raises(StepUpReplayError, match="time_step_replayed"):
        service.verify_and_consume(
            second,
            operation=StepUpOperation.RISK_LIMIT_INCREASE,
            one_time_code="synthetic-valid-code",
            now=NOW + timedelta(seconds=1),
        )


def test_five_failures_within_ten_minutes_lock_for_fifteen_minutes() -> None:
    service = _service()

    for minute in range(4):
        attempt_at = NOW + timedelta(minutes=minute)
        with pytest.raises(StepUpVerificationError, match="verification_failed"):
            service.verify_and_consume(
                _challenge(service, now=attempt_at),
                operation=StepUpOperation.LIVE_UNLOCK,
                one_time_code="synthetic-rejected-code",
                now=attempt_at,
            )

    fifth_at = NOW + timedelta(minutes=4)
    with pytest.raises(StepUpLockedError, match="step_up_locked"):
        service.verify_and_consume(
            _challenge(service, now=fifth_at),
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code="synthetic-rejected-code",
            now=fifth_at,
        )

    assert service.locked_until == fifth_at + timedelta(minutes=15)
    assert service.new_exposure_paused(fifth_at) is True
    with pytest.raises(NewExposurePausedError, match="new_exposure_paused"):
        service.require_new_exposure_allowed(fifth_at)
    with pytest.raises(StepUpLockedError, match="step_up_locked"):
        _challenge(service, now=fifth_at + timedelta(seconds=1))


def test_failures_outside_the_ten_minute_window_do_not_accumulate() -> None:
    service = _service()

    for minute in (0, 11, 22, 33, 44):
        attempt_at = NOW + timedelta(minutes=minute)
        with pytest.raises(StepUpVerificationError, match="verification_failed"):
            service.verify_and_consume(
                _challenge(service, now=attempt_at),
                operation=StepUpOperation.LIVE_UNLOCK,
                one_time_code="synthetic-rejected-code",
                now=attempt_at,
            )

    assert service.locked_until is None
    assert service.new_exposure_paused(NOW + timedelta(minutes=44)) is False


def test_lockout_and_new_exposure_pause_expire_after_fifteen_minutes() -> None:
    service = _service()
    for second in range(5):
        attempt_at = NOW + timedelta(seconds=second)
        expected_error = StepUpLockedError if second == 4 else StepUpVerificationError
        with pytest.raises(expected_error):
            service.verify_and_consume(
                _challenge(service, now=attempt_at),
                operation=StepUpOperation.LIVE_UNLOCK,
                one_time_code="synthetic-rejected-code",
                now=attempt_at,
            )

    lockout_end = NOW + timedelta(seconds=4, minutes=15)

    service.require_new_exposure_allowed(lockout_end)
    assert service.new_exposure_paused(lockout_end) is False


@pytest.mark.parametrize(
    "action",
    [StepUpRecoveryAction.RECOVERY, StepUpRecoveryAction.REBINDING],
)
def test_recovery_or_rebinding_relocks_live(action: StepUpRecoveryAction) -> None:
    live_lock = LiveLock.candidate_for_evidence_review(live_epoch=11)
    service = _service(lock=live_lock)

    service.recover_or_rebind(action)

    assert live_lock.state is LiveState.LOCKED
    assert live_lock.live_epoch == 12
    assert live_lock.reason_code == f"step_up_{action.value}"


def test_step_up_errors_do_not_disclose_the_supplied_code() -> None:
    marker = "synthetic-sensitive-code-marker"
    service = _service()

    with pytest.raises(StepUpVerificationError) as captured:
        service.verify_and_consume(
            _challenge(service),
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code=marker,
            now=NOW,
        )

    assert marker not in str(captured.value)


def test_forged_step_up_challenge_is_rejected() -> None:
    service = _service()
    forged = StepUpChallenge(
        challenge_hash=f"sha256:{'f' * 64}",
        operation=StepUpOperation.LIVE_UNLOCK,
        target_hash=TARGET_HASH,
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=30),
    )

    with pytest.raises(StepUpVerificationError, match="challenge_not_issued"):
        service.verify_and_consume(
            forged,
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code="synthetic-valid-code",
            now=NOW,
        )


def test_step_up_challenge_requires_a_canonical_target_hash() -> None:
    service = _service()

    with pytest.raises(ValueError, match="target_hash_required"):
        service.issue_challenge(
            operation=StepUpOperation.LIVE_UNLOCK,
            target_hash="sha256:plain-identifier-prohibited",
            now=NOW,
        )


def test_provider_time_step_requires_a_canonical_hash() -> None:
    provider = FakeTotpProvider(time_step_hash="sha256:raw-time-step-prohibited")
    service = _service(provider=provider)

    with pytest.raises(StepUpVerificationError, match="verification_failed"):
        service.verify_and_consume(
            _challenge(service),
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code="synthetic-valid-code",
            now=NOW,
        )


def test_consumed_time_step_survives_service_recreation() -> None:
    state_store = InMemoryStepUpStateStore()
    provider = FakeTotpProvider()
    first_service = StepUpService(provider, LiveLock.locked(), state_store=state_store)
    first_service.verify_and_consume(
        _challenge(first_service),
        operation=StepUpOperation.LIVE_UNLOCK,
        one_time_code="synthetic-valid-code",
        now=NOW,
    )
    recreated_service = StepUpService(provider, LiveLock.locked(), state_store=state_store)

    with pytest.raises(StepUpReplayError, match="time_step_replayed"):
        recreated_service.verify_and_consume(
            _challenge(recreated_service, now=NOW + timedelta(seconds=1)),
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code="synthetic-valid-code",
            now=NOW + timedelta(seconds=1),
        )


def test_failure_window_and_lockout_are_shared_across_service_instances() -> None:
    state_store = InMemoryStepUpStateStore()
    services = (
        StepUpService(FakeTotpProvider(), LiveLock.locked(), state_store=state_store),
        StepUpService(FakeTotpProvider(), LiveLock.locked(), state_store=state_store),
    )

    for second in range(5):
        service = services[second % 2]
        attempt_at = NOW + timedelta(seconds=second)
        expected_error = StepUpLockedError if second == 4 else StepUpVerificationError
        with pytest.raises(expected_error):
            service.verify_and_consume(
                _challenge(service, now=attempt_at),
                operation=StepUpOperation.LIVE_UNLOCK,
                one_time_code="synthetic-rejected-code",
                now=attempt_at,
            )

    assert all(service.new_exposure_paused(NOW + timedelta(seconds=4)) for service in services)


def test_shared_store_atomically_consumes_a_time_step_across_services() -> None:
    state_store = InMemoryStepUpStateStore()
    provider = BarrierTotpProvider(Barrier(2))
    services = (
        StepUpService(provider, LiveLock.locked(), state_store=state_store),
        StepUpService(provider, LiveLock.locked(), state_store=state_store),
    )
    challenges = (
        _challenge(services[0], now=NOW),
        _challenge(services[1], now=NOW + timedelta(seconds=1)),
    )

    def verify(service: StepUpService, challenge: StepUpChallenge, now: datetime) -> str:
        try:
            service.verify_and_consume(
                challenge,
                operation=StepUpOperation.LIVE_UNLOCK,
                one_time_code="synthetic-valid-code",
                now=now,
            )
        except StepUpReplayError:
            return "replayed"
        return "authorized"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = (
            executor.submit(verify, services[0], challenges[0], NOW),
            executor.submit(
                verify,
                services[1],
                challenges[1],
                NOW + timedelta(seconds=1),
            ),
        )

    assert sorted(result.result() for result in results) == ["authorized", "replayed"]


def test_vault_provider_failure_is_a_generic_verification_rejection() -> None:
    service = StepUpService(
        UnavailableTotpProvider(),
        LiveLock.locked(),
        state_store=InMemoryStepUpStateStore(),
    )

    with pytest.raises(StepUpVerificationError, match="verification_failed") as captured:
        service.verify_and_consume(
            _challenge(service),
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code="synthetic-code-not-retained",
            now=NOW,
        )

    assert "provider-unavailable" not in str(captured.value)
