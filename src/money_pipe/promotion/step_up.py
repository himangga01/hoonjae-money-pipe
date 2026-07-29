"""One-operation vault-backed TOTP step-up policy core."""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol, Self

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.promotion.evidence import content_hash
from money_pipe.promotion.live_lock import LiveLock
from money_pipe.promotion.state import (
    PromotionLiveState,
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


_STEP_UP_AUTHORIZATION_SEAL: Final = object()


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


class NewExposurePausePort(Protocol):
    """Durably pause every new-exposure path after a step-up lockout."""

    def pause_new_exposure(
        self,
        *,
        reason: str,
        occurred_at: datetime,
        locked_until: datetime,
    ) -> None:
        """Persist the account-wide pause or raise when it cannot be persisted."""
        ...


class VaultTotpVerifier(Protocol):
    """Narrow vault boundary that never returns or accepts a TOTP secret."""

    def verify_totp(
        self,
        *,
        key_ref: str,
        one_time_code: str,
        at: datetime,
    ) -> TotpVerification:
        """Verify one code against a vault-owned key reference."""
        ...


@dataclass(frozen=True, slots=True)
class VaultBackedTotpProvider:
    """Adapter binding the core provider port to a vault-owned TOTP key."""

    verifier: VaultTotpVerifier
    key_ref: str

    def __post_init__(self) -> None:
        if not self.key_ref or self.key_ref != self.key_ref.strip():
            raise ValueError("vault_key_reference_required")

    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        return self.verifier.verify_totp(
            key_ref=self.key_ref,
            one_time_code=one_time_code,
            at=at,
        )


@dataclass(frozen=True, slots=True)
class PromotionStepUpTarget:
    """All authority values cryptographically bound to one step-up operation."""

    operation: StepUpOperation
    execution_attestation_id: str
    promotion_decision_hash: str
    approval_event_hash: str
    risk_policy_hash: str
    live_epoch: int
    risk_policy_epoch: int
    current_exposure_usdt: Decimal
    requested_exposure_usdt: Decimal

    def __post_init__(self) -> None:
        for value in (
            self.execution_attestation_id,
            self.promotion_decision_hash,
            self.approval_event_hash,
            self.risk_policy_hash,
        ):
            if not is_canonical_sha256_reference(value):
                raise ValueError("canonical_sha256_reference_required")
        for epoch in (self.live_epoch, self.risk_policy_epoch):
            if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
                raise ValueError("nonnegative_epoch_required")
        for value in (
            self.current_exposure_usdt,
            self.requested_exposure_usdt,
        ):
            if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
                raise ValueError("nonnegative_finite_exposure_required")
        if self.requested_exposure_usdt <= 0:
            raise ValueError("bounded_exposure_required")
        if (
            self.operation is StepUpOperation.RISK_LIMIT_INCREASE
            and self.requested_exposure_usdt <= self.current_exposure_usdt
        ):
            raise ValueError("risk_increase_required")

    @property
    def target_hash(self) -> str:
        return content_hash(self)


@dataclass(frozen=True, slots=True)
class StepUpChallenge:
    """Thirty-second, operation-bound challenge metadata."""

    challenge_hash: str
    operation: StepUpOperation
    target_hash: str
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True, init=False)
class StepUpAuthorization:
    """Single-use authorization result bound to one operation."""

    challenge_hash: str
    operation: StepUpOperation
    target_hash: str
    verified_at: datetime
    _state_store: object | None = field(default=None, repr=False, compare=False)
    _seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise StepUpError("step_up_authorization_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        state_store: object,
        challenge_hash: str,
        operation: StepUpOperation,
        target_hash: str,
        verified_at: datetime,
    ) -> Self:
        instance = object.__new__(cls)
        for name, value in (
            ("challenge_hash", challenge_hash),
            ("operation", operation),
            ("target_hash", target_hash),
            ("verified_at", verified_at),
            ("_state_store", state_store),
            ("_seal", _STEP_UP_AUTHORIZATION_SEAL),
        ):
            object.__setattr__(instance, name, value)
        return instance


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

    __slots__ = ("_exposure_pause", "_live_lock", "_provider")

    def __init__(
        self,
        provider: TotpProvider,
        live_lock: LiveLock,
        *,
        exposure_pause: NewExposurePausePort,
    ) -> None:
        if exposure_pause is None or not callable(
            getattr(exposure_pause, "pause_new_exposure", None)
        ):
            raise StepUpError("new_exposure_pause_port_required")
        self._provider = provider
        self._live_lock = live_lock
        self._exposure_pause = exposure_pause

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

    def issue_bound_challenge(
        self,
        target: PromotionStepUpTarget,
        *,
        now: datetime,
    ) -> StepUpChallenge:
        """Issue a challenge bound to promotion, approval, exposure, and epochs."""
        self._require_current_target(target)
        return self.issue_challenge(
            operation=target.operation,
            target_hash=target.target_hash,
            now=now,
        )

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

        return StepUpAuthorization._mint(
            state_store=self._live_lock._state_store,
            challenge_hash=challenge.challenge_hash,
            operation=operation,
            target_hash=challenge.target_hash,
            verified_at=now,
        )

    def verify_bound_and_consume(
        self,
        challenge: StepUpChallenge,
        *,
        target: PromotionStepUpTarget,
        one_time_code: str,
        now: datetime,
    ) -> StepUpAuthorization:
        """Verify only the exact immutable target used to issue the challenge."""
        if (
            challenge.operation is not target.operation
            or challenge.target_hash != target.target_hash
        ):
            raise StepUpOperationMismatchError("target_mismatch")
        self._require_current_target(target)
        return self.verify_and_consume(
            challenge,
            operation=target.operation,
            one_time_code=one_time_code,
            now=now,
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

    def _require_current_target(self, target: PromotionStepUpTarget) -> None:
        with self._live_lock._transaction() as state:
            if (
                state.execution_attestation_id != target.execution_attestation_id
                or state.live_epoch != target.live_epoch
                or state.risk_policy_epoch != target.risk_policy_epoch
            ):
                raise StepUpOperationMismatchError("security_binding_mismatch")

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
        locked_until: datetime | None = None
        with self._live_lock._transaction() as state:
            self._advance_time(state, now)
            cutoff = now - self.FAILURE_WINDOW
            while state.failure_times and state.failure_times[0] < cutoff:
                state.failure_times.popleft()
            already_locked = (
                state.locked_until is not None and now < state.locked_until
            )
            state.failure_times.append(now)
            locked = len(state.failure_times) >= self.FAILURE_THRESHOLD
            if locked:
                proposed_until = now + self.LOCKOUT_DURATION
                if state.locked_until is None or proposed_until > state.locked_until:
                    state.locked_until = proposed_until
                locked_until = state.locked_until
                if (
                    not already_locked
                    and state.live_state is not PromotionLiveState.LATCHED
                ):
                    relock_promotion_state(state, "step_up_locked")
        if locked:
            assert locked_until is not None
            try:
                self._exposure_pause.pause_new_exposure(
                    reason="step_up_locked",
                    occurred_at=now,
                    locked_until=locked_until,
                )
            except Exception:
                raise StepUpLockedError("new_exposure_pause_failed") from None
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


def require_step_up_authorization(
    authorization: object,
    *,
    live_lock: LiveLock,
) -> StepUpAuthorization:
    """Verify issuer provenance and durable challenge consumption."""
    if (
        type(authorization) is not StepUpAuthorization
        or getattr(authorization, "_seal", None) is not _STEP_UP_AUTHORIZATION_SEAL
        or getattr(authorization, "_state_store", None) is not live_lock._state_store
    ):
        raise StepUpError("trusted_step_up_authorization_required")
    with live_lock._transaction() as state:
        challenge = state.issued_challenges.get(authorization.challenge_hash)
        if (
            authorization.challenge_hash not in state.consumed_challenges
            or challenge is None
            or challenge.operation != authorization.operation.value
            or challenge.target_hash != authorization.target_hash
            or authorization.verified_at < challenge.issued_at
            or authorization.verified_at >= challenge.expires_at
        ):
            raise StepUpError("trusted_step_up_authorization_required")
    return authorization
