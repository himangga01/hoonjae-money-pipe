"""One-operation vault-backed TOTP step-up policy core."""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.promotion.live_lock import LiveLock
from money_pipe.promotion.state import (
    PromotionSecurityState,
    StoredStepUpChallenge,
    relock_promotion_state,
)


class StepUpError(PermissionError):
    """Base class for safe step-up rejection reasons."""


class StepUpVerificationError(StepUpError):
    """The provider rejected or could not verify the one-time code."""


class StepUpExpiredError(StepUpError):
    """The 30-second challenge lifetime elapsed."""


class StepUpReplayError(StepUpError):
    """The challenge or TOTP time-step was already consumed."""


class StepUpOperationMismatchError(StepUpError):
    """The requested operation differs from the bound operation."""


class StepUpLockedError(StepUpError):
    """Too many recent failures locked step-up verification."""


class NewExposurePausedError(StepUpError):
    """A step-up lockout currently blocks new exposure."""


class StepUpTimeError(StepUpError):
    """The caller supplied a non-UTC or regressing security time."""


class StepUpOperation(StrEnum):
    """Operations requiring an independent factor."""

    LIVE_UNLOCK = "live_unlock"
    RISK_LIMIT_INCREASE = "risk_limit_increase"


class StepUpRecoveryAction(StrEnum):
    """Host-local recovery actions that must relock live."""

    RECOVERY = "recovery"
    REBINDING = "rebinding"


@dataclass(frozen=True, slots=True)
class TotpVerification:
    """Vault-provider result containing no TOTP secret or supplied code."""

    accepted: bool
    time_step_hash: str | None


class TotpProvider(Protocol):
    """Port implemented by a vault-backed TOTP verifier."""

    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        """Verify in the provider without exposing its secret."""
        ...


@dataclass(frozen=True, slots=True)
class StepUpChallenge:
    """Thirty-second, operation-bound challenge metadata."""

    challenge_hash: str
    operation: StepUpOperation
    target_hash: str
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class StepUpAuthorization:
    """Single-use authorization result bound to one operation."""

    challenge_hash: str
    operation: StepUpOperation
    target_hash: str
    verified_at: datetime


def _stored_challenge(challenge: StepUpChallenge) -> StoredStepUpChallenge:
    return StoredStepUpChallenge(
        challenge_hash=challenge.challenge_hash,
        operation=challenge.operation.value,
        target_hash=challenge.target_hash,
        issued_at=challenge.issued_at,
        expires_at=challenge.expires_at,
    )


class StepUpService:
    """Policy core sharing the live-lock durable unit-of-work."""

    CHALLENGE_TTL = timedelta(seconds=30)
    FAILURE_WINDOW = timedelta(minutes=10)
    FAILURE_THRESHOLD = 5
    LOCKOUT_DURATION = timedelta(minutes=15)

    __slots__ = ("_live_lock", "_provider")

    def __init__(self, provider: TotpProvider, live_lock: LiveLock) -> None:
        self._provider = provider
        self._live_lock = live_lock

    @property
    def locked_until(self) -> datetime | None:
        with self._live_lock._transaction() as state:
            return state.locked_until

    def issue_challenge(
        self,
        *,
        operation: StepUpOperation,
        target_hash: str,
        now: datetime,
    ) -> StepUpChallenge:
        """Issue only opaque hash metadata and never a TOTP secret."""
        with self._live_lock._transaction() as state:
            self._advance_time(state, now)
            self._require_not_locked(state, now)
            if not is_canonical_sha256_reference(target_hash):
                raise ValueError("target_hash_required")
            state.challenge_sequence += 1
            challenge_material = (
                f"{operation.value}|{target_hash}|{now.isoformat()}|{state.challenge_sequence}"
            ).encode()
            challenge_hash = f"sha256:{hashlib.sha256(challenge_material).hexdigest()}"
            challenge = StepUpChallenge(
                challenge_hash=challenge_hash,
                operation=operation,
                target_hash=target_hash,
                issued_at=now,
                expires_at=now + self.CHALLENGE_TTL,
            )
            state.issued_challenges[challenge_hash] = _stored_challenge(challenge)
            return challenge

    def verify_and_consume(
        self,
        challenge: StepUpChallenge,
        *,
        operation: StepUpOperation,
        one_time_code: str,
        now: datetime,
    ) -> StepUpAuthorization:
        """Verify and persist consumption before returning authorization."""
        with self._live_lock._transaction() as state:
            self._validate_challenge(state, challenge, operation=operation, now=now)

        try:
            verification = self._provider.verify(one_time_code, at=now)
        except Exception:
            self._record_failure(now)
            raise StepUpVerificationError("verification_failed") from None

        if (
            not verification.accepted
            or verification.time_step_hash is None
            or not is_canonical_sha256_reference(verification.time_step_hash)
        ):
            self._record_failure(now)
            raise StepUpVerificationError("verification_failed")

        time_step_replayed = False
        with self._live_lock._transaction() as state:
            self._validate_challenge(state, challenge, operation=operation, now=now)
            if verification.time_step_hash in state.consumed_time_steps:
                state.consumed_challenges.add(challenge.challenge_hash)
                time_step_replayed = True
            else:
                state.consumed_challenges.add(challenge.challenge_hash)
                state.consumed_time_steps.add(verification.time_step_hash)

        if time_step_replayed:
            raise StepUpReplayError("time_step_replayed")

        return StepUpAuthorization(
            challenge_hash=challenge.challenge_hash,
            operation=operation,
            target_hash=challenge.target_hash,
            verified_at=now,
        )

    def new_exposure_paused(self, now: datetime) -> bool:
        """Return whether the 15-minute security pause is active."""
        with self._live_lock._transaction() as state:
            self._advance_time(state, now)
            return state.locked_until is not None and now < state.locked_until

    def require_new_exposure_allowed(self, now: datetime) -> None:
        """Fail closed while a step-up lockout pauses new exposure."""
        if self.new_exposure_paused(now):
            raise NewExposurePausedError("new_exposure_paused")

    def recover_or_rebind(self, action: StepUpRecoveryAction) -> None:
        """Atomically clear transient state, increment the epoch, and relock live."""
        with self._live_lock._transaction() as state:
            state.failure_times.clear()
            state.issued_challenges.clear()
            state.locked_until = None
            relock_promotion_state(state, f"step_up_{action.value}")

    @staticmethod
    def _require_not_locked(state: PromotionSecurityState, now: datetime) -> None:
        if state.locked_until is not None and now < state.locked_until:
            raise StepUpLockedError("step_up_locked")

    @staticmethod
    def _advance_time(state: PromotionSecurityState, now: datetime) -> None:
        offset = now.utcoffset() if now.tzinfo is not None else None
        if offset != timedelta(0):
            raise StepUpTimeError("utc_time_required")
        if state.last_observed_at is not None and now < state.last_observed_at:
            raise StepUpTimeError("time_regression")
        if state.last_observed_at is None or now > state.last_observed_at:
            state.last_observed_at = now

    def _record_failure(self, now: datetime) -> None:
        locked = False
        with self._live_lock._transaction() as state:
            self._advance_time(state, now)
            cutoff = now - self.FAILURE_WINDOW
            while state.failure_times and state.failure_times[0] < cutoff:
                state.failure_times.popleft()
            state.failure_times.append(now)
            locked = len(state.failure_times) >= self.FAILURE_THRESHOLD
            if locked:
                proposed_until = now + self.LOCKOUT_DURATION
                if state.locked_until is None or proposed_until > state.locked_until:
                    state.locked_until = proposed_until
        if locked:
            raise StepUpLockedError("step_up_locked")

    @classmethod
    def _validate_challenge(
        cls,
        state: PromotionSecurityState,
        challenge: StepUpChallenge,
        *,
        operation: StepUpOperation,
        now: datetime,
    ) -> None:
        cls._advance_time(state, now)
        cls._require_not_locked(state, now)
        if challenge.challenge_hash in state.consumed_challenges:
            raise StepUpReplayError("challenge_replayed")
        if state.issued_challenges.get(challenge.challenge_hash) != _stored_challenge(challenge):
            raise StepUpVerificationError("challenge_not_issued")
        if challenge.operation is not operation:
            raise StepUpOperationMismatchError("operation_mismatch")
        if now >= challenge.expires_at:
            raise StepUpExpiredError("challenge_expired")
