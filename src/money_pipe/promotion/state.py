"""Atomic durable-state port shared by promotion security services."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from threading import RLock
from typing import Protocol


class PromotionLiveState(StrEnum):
    """Persisted live-lock states."""

    LOCKED = "locked"
    CANDIDATE = "candidate"
    UNLOCKED = "unlocked"
    LATCHED = "latched"


@dataclass(frozen=True, slots=True)
class StoredStepUpChallenge:
    """Persistence representation without provider secrets or supplied codes."""

    challenge_hash: str
    operation: str
    target_hash: str
    issued_at: datetime
    expires_at: datetime


@dataclass(slots=True)
class PromotionSecurityState:
    """One transaction boundary for live, attestation, and step-up authority."""

    live_state: PromotionLiveState = PromotionLiveState.LOCKED
    live_epoch: int = 0
    risk_policy_epoch: int = 0
    reason_code: str = "default_locked"
    execution_attestation_id: str | None = None
    execution_artifacts_json: str | None = None
    execution_attestation_epoch: int | None = None
    challenge_sequence: int = 0
    consumed_challenges: set[str] = field(default_factory=set)
    consumed_time_steps: set[str] = field(default_factory=set)
    failure_times: deque[datetime] = field(default_factory=deque)
    issued_challenges: dict[str, StoredStepUpChallenge] = field(default_factory=dict)
    locked_until: datetime | None = None
    last_observed_at: datetime | None = None

    def clone(self) -> PromotionSecurityState:
        """Copy every mutable collection for copy-on-commit transactions."""
        return PromotionSecurityState(
            live_state=self.live_state,
            live_epoch=self.live_epoch,
            risk_policy_epoch=self.risk_policy_epoch,
            reason_code=self.reason_code,
            execution_attestation_id=self.execution_attestation_id,
            execution_artifacts_json=self.execution_artifacts_json,
            execution_attestation_epoch=self.execution_attestation_epoch,
            challenge_sequence=self.challenge_sequence,
            consumed_challenges=set(self.consumed_challenges),
            consumed_time_steps=set(self.consumed_time_steps),
            failure_times=deque(self.failure_times),
            issued_challenges=dict(self.issued_challenges),
            locked_until=self.locked_until,
            last_observed_at=self.last_observed_at,
        )

    def validate(self) -> None:
        """Reject states that cannot be committed in the locked-core phase."""
        if self.live_epoch < 0 or self.risk_policy_epoch < 0:
            raise ValueError("epoch_must_be_non_negative")
        if self.live_state is PromotionLiveState.UNLOCKED:
            raise PermissionError("verified_live_transition_required")


class PromotionStateStore(Protocol):
    """Durable unit-of-work port implemented by PostgreSQL in a later task."""

    def transaction(self) -> AbstractContextManager[PromotionSecurityState]:
        """Lock, load, and atomically commit one promotion state transition."""
        ...


class InMemoryPromotionStateStore:
    """Thread-safe copy-on-commit adapter for deterministic core tests."""

    __slots__ = ("_lock", "_state")

    def __init__(self, initial_state: PromotionSecurityState) -> None:
        initial_state.validate()
        self._lock = RLock()
        self._state = initial_state.clone()

    @classmethod
    def locked(
        cls,
        *,
        live_epoch: int = 0,
        risk_policy_epoch: int = 0,
    ) -> InMemoryPromotionStateStore:
        """Create the mandatory default-locked state."""
        return cls(
            PromotionSecurityState(
                live_state=PromotionLiveState.LOCKED,
                live_epoch=live_epoch,
                risk_policy_epoch=risk_policy_epoch,
                reason_code="default_locked",
            )
        )

    @classmethod
    def candidate(
        cls,
        *,
        live_epoch: int = 0,
        risk_policy_epoch: int = 0,
    ) -> InMemoryPromotionStateStore:
        """Create a non-submitting state for evidence evaluation."""
        return cls(
            PromotionSecurityState(
                live_state=PromotionLiveState.CANDIDATE,
                live_epoch=live_epoch,
                risk_policy_epoch=risk_policy_epoch,
                reason_code="evidence_review",
            )
        )

    @contextmanager
    def transaction(self) -> Iterator[PromotionSecurityState]:
        """Commit the full state only after a successful validated transition."""
        with self._lock:
            working = self._state.clone()
            try:
                yield working
            except BaseException:
                raise
            else:
                working.validate()
                self._state = working.clone()


def relock_promotion_state(state: PromotionSecurityState, reason_code: str) -> int:
    """Increment the durable epoch before returning to the locked state."""
    state.live_epoch += 1
    state.live_state = PromotionLiveState.LOCKED
    state.reason_code = reason_code
    return state.live_epoch
