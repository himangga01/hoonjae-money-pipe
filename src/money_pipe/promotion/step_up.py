"""One-operation vault-backed TOTP step-up policy core."""

import hashlib
from collections import deque
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from threading import RLock
from typing import Protocol

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.promotion.live_lock import LiveLock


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


@dataclass(slots=True)
class StepUpSecurityState:
    """Persistable replay, failure-window, and lockout projection."""

    challenge_sequence: int = 0
    consumed_challenges: set[str] = field(default_factory=set)
    consumed_time_steps: set[str] = field(default_factory=set)
    failure_times: deque[datetime] = field(default_factory=deque)
    issued_challenges: dict[str, StepUpChallenge] = field(default_factory=dict)
    locked_until: datetime | None = None

    def clone(self) -> StepUpSecurityState:
        """Copy mutable collections across the state-store boundary."""
        return StepUpSecurityState(
            challenge_sequence=self.challenge_sequence,
            consumed_challenges=set(self.consumed_challenges),
            consumed_time_steps=set(self.consumed_time_steps),
            failure_times=deque(self.failure_times),
            issued_challenges=dict(self.issued_challenges),
            locked_until=self.locked_until,
        )


class StepUpStateStore(Protocol):
    """Durable port shared by every step-up service process."""

    def transaction(self) -> AbstractContextManager[StepUpSecurityState]:
        """Lock, load, and atomically commit one state transition."""
        ...


class InMemoryStepUpStateStore:
    """Deterministic shared state-store adapter for unit tests."""

    __slots__ = ("_lock", "_state")

    def __init__(self) -> None:
        self._lock = RLock()
        self._state = StepUpSecurityState()

    @contextmanager
    def transaction(self) -> Iterator[StepUpSecurityState]:
        with self._lock:
            state = self._state.clone()
            yield state
            self._state = state.clone()


class StepUpService:
    """Policy core backed by an explicitly injected durable state-store port."""

    CHALLENGE_TTL = timedelta(seconds=30)
    FAILURE_WINDOW = timedelta(minutes=10)
    FAILURE_THRESHOLD = 5
    LOCKOUT_DURATION = timedelta(minutes=15)

    __slots__ = ("_live_lock", "_provider", "_state_store")

    def __init__(
        self,
        provider: TotpProvider,
        live_lock: LiveLock,
        *,
        state_store: StepUpStateStore,
    ) -> None:
        self._provider = provider
        self._live_lock = live_lock
        self._state_store = state_store

    @property
    def locked_until(self) -> datetime | None:
        with self._state_store.transaction() as state:
            return state.locked_until

    def issue_challenge(
        self,
        *,
        operation: StepUpOperation,
        target_hash: str,
        now: datetime,
    ) -> StepUpChallenge:
        """Issue only opaque hash metadata and never a TOTP secret."""
        with self._state_store.transaction() as state:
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
            state.issued_challenges[challenge_hash] = challenge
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
        with self._state_store.transaction() as state:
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
        with self._state_store.transaction() as state:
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
        with self._state_store.transaction() as state:
            return state.locked_until is not None and now < state.locked_until

    def require_new_exposure_allowed(self, now: datetime) -> None:
        """Fail closed while a step-up lockout pauses new exposure."""
        if self.new_exposure_paused(now):
            raise NewExposurePausedError("new_exposure_paused")

    def recover_or_rebind(self, action: StepUpRecoveryAction) -> None:
        """Clear transient failures and increment the live epoch before relocking."""
        with self._state_store.transaction() as state:
            state.failure_times.clear()
            state.issued_challenges.clear()
            state.locked_until = None
        self._live_lock.relock(f"step_up_{action.value}")

    @staticmethod
    def _require_not_locked(state: StepUpSecurityState, now: datetime) -> None:
        if state.locked_until is not None and now < state.locked_until:
            raise StepUpLockedError("step_up_locked")

    def _record_failure(self, now: datetime) -> None:
        with self._state_store.transaction() as state:
            cutoff = now - self.FAILURE_WINDOW
            while state.failure_times and state.failure_times[0] < cutoff:
                state.failure_times.popleft()
            state.failure_times.append(now)
            locked = len(state.failure_times) >= self.FAILURE_THRESHOLD
            if locked:
                state.locked_until = now + self.LOCKOUT_DURATION
        if locked:
            raise StepUpLockedError("step_up_locked")

    @classmethod
    def _validate_challenge(
        cls,
        state: StepUpSecurityState,
        challenge: StepUpChallenge,
        *,
        operation: StepUpOperation,
        now: datetime,
    ) -> None:
        cls._require_not_locked(state, now)
        if challenge.challenge_hash in state.consumed_challenges:
            raise StepUpReplayError("challenge_replayed")
        if state.issued_challenges.get(challenge.challenge_hash) != challenge:
            raise StepUpVerificationError("challenge_not_issued")
        if challenge.operation is not operation:
            raise StepUpOperationMismatchError("operation_mismatch")
        if now >= challenge.expires_at:
            raise StepUpExpiredError("challenge_expired")
