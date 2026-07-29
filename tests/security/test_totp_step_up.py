"""승격 작업의 attestation·노출 한도·승인 결속과 TOTP 공격 방어를 검증한다."""

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.promotion.live_lock import LiveLock
from money_pipe.promotion.step_up import (
    PromotionStepUpTarget,
    StepUpOperation,
    StepUpOperationMismatchError,
    StepUpReplayError,
    StepUpService,
    StepUpVerificationError,
    TotpVerification,
    VaultBackedTotpProvider,
)

pytestmark = pytest.mark.security

NOW = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)


def _hash(marker: str) -> str:
    return f"sha256:{marker * 64}"


@dataclass(slots=True)
class FakeVault:
    accepted_code: str = "synthetic-valid-code"

    def verify_totp(
        self,
        *,
        key_ref: str,
        one_time_code: str,
        at: datetime,
    ) -> TotpVerification:
        del key_ref, at
        if one_time_code == self.accepted_code:
            return TotpVerification(True, _hash("e"))
        return TotpVerification(False, None)


@dataclass(slots=True)
class _RecordingExposurePause:
    calls: list[tuple[str, datetime, datetime]] = field(default_factory=list)

    def pause_new_exposure(
        self,
        *,
        reason: str,
        occurred_at: datetime,
        locked_until: datetime,
    ) -> None:
        self.calls.append((reason, occurred_at, locked_until))


class _FailingExposurePause:
    def pause_new_exposure(
        self,
        *,
        reason: str,
        occurred_at: datetime,
        locked_until: datetime,
    ) -> None:
        del reason, occurred_at, locked_until
        raise RuntimeError("synthetic-pause-store-unavailable")


def _target(
    operation: StepUpOperation = StepUpOperation.LIVE_UNLOCK,
) -> PromotionStepUpTarget:
    return PromotionStepUpTarget(
        operation=operation,
        execution_attestation_id=_hash("1"),
        promotion_decision_hash=_hash("2"),
        approval_event_hash=_hash("3"),
        risk_policy_hash=_hash("4"),
        live_epoch=7,
        risk_policy_epoch=5,
        current_exposure_usdt=Decimal("0"),
        requested_exposure_usdt=Decimal("100"),
    )


def _service(
    exposure_pause: object | None = None,
) -> tuple[StepUpService, LiveLock]:
    live_lock = LiveLock.locked(live_epoch=7, risk_policy_epoch=5)
    live_lock.bind_attestation(_hash("1"))
    provider = VaultBackedTotpProvider(FakeVault(), key_ref="money-pipe/live-step-up")
    return (
        StepUpService(
            provider,
            live_lock,
            exposure_pause=exposure_pause or _RecordingExposurePause(),
        ),
        live_lock,
    )


def test_live_promotion_challenge_is_bound_to_every_authority_field() -> None:
    service, _ = _service()
    target = _target()
    challenge = service.issue_bound_challenge(target, now=NOW)

    for changed in (
        replace(target, execution_attestation_id=_hash("a")),
        replace(target, promotion_decision_hash=_hash("b")),
        replace(target, approval_event_hash=_hash("c")),
        replace(target, risk_policy_hash=_hash("d")),
        replace(target, live_epoch=8),
        replace(target, risk_policy_epoch=6),
        replace(target, requested_exposure_usdt=Decimal("101")),
    ):
        with pytest.raises(StepUpOperationMismatchError, match="target_mismatch"):
            service.verify_bound_and_consume(
                challenge,
                target=changed,
                one_time_code="synthetic-valid-code",
                now=NOW,
            )

    authorization = service.verify_bound_and_consume(
        challenge,
        target=target,
        one_time_code="synthetic-valid-code",
        now=NOW,
    )
    assert authorization.target_hash == target.target_hash


def test_risk_increase_requires_a_strictly_higher_bounded_exposure() -> None:
    with pytest.raises(ValueError, match="risk_increase_required"):
        replace(
            _target(StepUpOperation.RISK_LIMIT_INCREASE),
            current_exposure_usdt=Decimal("100"),
            requested_exposure_usdt=Decimal("100"),
        )


def test_consumed_bound_challenge_and_time_step_cannot_replay() -> None:
    service, _ = _service()
    target = _target()
    first = service.issue_bound_challenge(target, now=NOW)
    service.verify_bound_and_consume(
        first,
        target=target,
        one_time_code="synthetic-valid-code",
        now=NOW,
    )

    with pytest.raises(StepUpReplayError, match="challenge_replayed"):
        service.verify_bound_and_consume(
            first,
            target=target,
            one_time_code="synthetic-valid-code",
            now=NOW,
        )

    second = service.issue_bound_challenge(target, now=NOW + timedelta(seconds=1))
    with pytest.raises(StepUpReplayError, match="time_step_replayed"):
        service.verify_bound_and_consume(
            second,
            target=target,
            one_time_code="synthetic-valid-code",
            now=NOW + timedelta(seconds=1),
        )


def test_five_bound_failures_lock_step_up_and_pause_new_exposure() -> None:
    pause = _RecordingExposurePause()
    service, _ = _service(pause)
    target = _target()

    for second in range(5):
        at = NOW + timedelta(seconds=second)
        challenge = service.issue_bound_challenge(target, now=at)
        expected = "step_up_locked" if second == 4 else "verification_failed"
        with pytest.raises((StepUpVerificationError, PermissionError), match=expected):
            service.verify_bound_and_consume(
                challenge,
                target=target,
                one_time_code="synthetic-rejected-code",
                now=at,
            )

    assert service.new_exposure_paused(NOW + timedelta(seconds=4))
    assert pause.calls == [
        (
            "step_up_locked",
            NOW + timedelta(seconds=4),
            NOW + timedelta(minutes=15, seconds=4),
        )
    ]


def test_lockout_pause_failure_relocks_live_authority() -> None:
    service, live_lock = _service(_FailingExposurePause())
    target = _target()

    for second in range(4):
        at = NOW + timedelta(seconds=second)
        challenge = service.issue_bound_challenge(target, now=at)
        with pytest.raises(StepUpVerificationError, match="verification_failed"):
            service.verify_bound_and_consume(
                challenge,
                target=target,
                one_time_code="synthetic-rejected-code",
                now=at,
            )

    at = NOW + timedelta(seconds=4)
    challenge = service.issue_bound_challenge(target, now=at)
    with pytest.raises(PermissionError, match="new_exposure_pause_failed"):
        service.verify_bound_and_consume(
            challenge,
            target=target,
            one_time_code="synthetic-rejected-code",
            now=at,
        )

    assert live_lock.live_epoch == 8
    assert live_lock.reason_code == "step_up_pause_failed"
