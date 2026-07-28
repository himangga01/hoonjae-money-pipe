"""Fail-closed live submission authority backed by one durable state port."""

from contextlib import AbstractContextManager
from dataclasses import dataclass

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.promotion.state import (
    InMemoryPromotionStateStore,
    PromotionLiveState,
    PromotionSecurityState,
    PromotionStateStore,
    relock_promotion_state,
)

LiveState = PromotionLiveState


class LiveAuthorityError(PermissionError):
    """Report a safe live-authority rejection reason."""


@dataclass(frozen=True, slots=True)
class SubmissionAuthorityEvidence:
    """Hashed authority references compared immediately before submission."""

    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    approval_event_hash: str


class LiveLock:
    """Projection over the durable promotion security state."""

    __slots__ = ("_state_store",)

    def __init__(
        self,
        *,
        state: LiveState,
        live_epoch: int,
        reason_code: str,
        risk_policy_epoch: int = 0,
    ) -> None:
        if live_epoch < 0 or risk_policy_epoch < 0:
            raise ValueError("epoch_must_be_non_negative")
        if state is LiveState.UNLOCKED:
            raise LiveAuthorityError("verified_live_transition_required")
        self._state_store: PromotionStateStore = InMemoryPromotionStateStore(
            PromotionSecurityState(
                live_state=state,
                live_epoch=live_epoch,
                risk_policy_epoch=risk_policy_epoch,
                reason_code=reason_code,
            )
        )

    @classmethod
    def from_state_store(cls, state_store: PromotionStateStore) -> LiveLock:
        """Attach another process-local projection to the same durable store."""
        instance = cls.__new__(cls)
        instance._state_store = state_store
        with instance._transaction() as state:
            if state.live_state is LiveState.UNLOCKED:
                raise LiveAuthorityError("verified_live_transition_required")
        return instance

    @classmethod
    def locked(cls, *, live_epoch: int = 0, risk_policy_epoch: int = 0) -> LiveLock:
        """Create the mandatory default-locked state."""
        return cls(
            state=LiveState.LOCKED,
            live_epoch=live_epoch,
            risk_policy_epoch=risk_policy_epoch,
            reason_code="default_locked",
        )

    @classmethod
    def candidate_for_evidence_review(
        cls,
        *,
        live_epoch: int = 0,
        risk_policy_epoch: int = 0,
    ) -> LiveLock:
        """Create a non-submitting candidate state for evidence evaluation."""
        return cls(
            state=LiveState.CANDIDATE,
            live_epoch=live_epoch,
            risk_policy_epoch=risk_policy_epoch,
            reason_code="evidence_review",
        )

    @property
    def state(self) -> LiveState:
        with self._transaction() as state:
            return state.live_state

    @property
    def live_epoch(self) -> int:
        with self._transaction() as state:
            return state.live_epoch

    @property
    def risk_policy_epoch(self) -> int:
        with self._transaction() as state:
            return state.risk_policy_epoch

    @property
    def reason_code(self) -> str:
        with self._transaction() as state:
            return state.reason_code

    @property
    def execution_attestation_id(self) -> str | None:
        with self._transaction() as state:
            return state.execution_attestation_id

    def bind_attestation(self, attestation_id: str) -> None:
        """Bind only a content hash, never account identity or raw evidence."""
        if not is_canonical_sha256_reference(attestation_id):
            raise LiveAuthorityError("attestation_hash_required")
        with self._transaction() as state:
            state.execution_attestation_id = attestation_id

    def relock(self, reason_code: str) -> int:
        """Atomically increment the durable epoch and relock every projection."""
        with self._transaction() as state:
            return relock_promotion_state(state, reason_code)

    def mark_candidate(self, reason_code: str = "bounded_live_candidate") -> None:
        """Record a non-submitting evidence candidate without unlocking live."""
        with self._transaction() as state:
            if state.live_state is LiveState.LATCHED:
                raise LiveAuthorityError("latched_live_state")
            state.live_state = LiveState.CANDIDATE
            state.reason_code = reason_code

    def require_submission_authority(
        self,
        evidence: SubmissionAuthorityEvidence | None,
    ) -> None:
        """Reject absent, stale, mismatched, or still-locked live authority."""
        if evidence is None:
            raise LiveAuthorityError("authority_evidence_required")
        with self._transaction() as state:
            if evidence.live_epoch != state.live_epoch:
                raise LiveAuthorityError("stale_live_epoch")
            if evidence.risk_policy_epoch != state.risk_policy_epoch:
                raise LiveAuthorityError("stale_risk_policy_epoch")
            if evidence.execution_attestation_id != state.execution_attestation_id:
                raise LiveAuthorityError("stale_execution_attestation")
            if not is_canonical_sha256_reference(evidence.approval_event_hash):
                raise LiveAuthorityError("approval_evidence_required")
            raise LiveAuthorityError("live_locked")

    def _transaction(self) -> AbstractContextManager[PromotionSecurityState]:
        """Share the trusted unit-of-work with sibling promotion services."""
        return self._state_store.transaction()
