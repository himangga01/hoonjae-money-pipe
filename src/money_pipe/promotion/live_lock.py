"""Fail-closed live submission authority and monotonic relocking."""

from dataclasses import dataclass
from enum import StrEnum

from money_pipe.config import is_canonical_sha256_reference


class LiveAuthorityError(PermissionError):
    """Report a safe live-authority rejection reason."""


class LiveState(StrEnum):
    """Persisted live-lock states."""

    LOCKED = "locked"
    CANDIDATE = "candidate"
    UNLOCKED = "unlocked"
    LATCHED = "latched"


@dataclass(frozen=True, slots=True)
class SubmissionAuthorityEvidence:
    """Hashed authority references compared immediately before submission."""

    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    approval_event_hash: str


class LiveLock:
    """Mutable in-process projection of the durable live lock."""

    __slots__ = (
        "_execution_attestation_id",
        "_live_epoch",
        "_reason_code",
        "_risk_policy_epoch",
        "_state",
    )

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
        self._state = state
        self._live_epoch = live_epoch
        self._risk_policy_epoch = risk_policy_epoch
        self._reason_code = reason_code
        self._execution_attestation_id: str | None = None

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
        return self._state

    @property
    def live_epoch(self) -> int:
        return self._live_epoch

    @property
    def risk_policy_epoch(self) -> int:
        return self._risk_policy_epoch

    @property
    def reason_code(self) -> str:
        return self._reason_code

    def bind_attestation(self, attestation_id: str) -> None:
        """Bind only a content hash, never account identity or raw evidence."""
        if not is_canonical_sha256_reference(attestation_id):
            raise LiveAuthorityError("attestation_hash_required")
        self._execution_attestation_id = attestation_id

    def relock(self, reason_code: str) -> int:
        """Increment the epoch before returning to the locked state."""
        self._live_epoch += 1
        self._state = LiveState.LOCKED
        self._reason_code = reason_code
        return self._live_epoch

    def require_submission_authority(
        self,
        evidence: SubmissionAuthorityEvidence | None,
    ) -> None:
        """Reject absent, stale, mismatched, or still-locked live authority."""
        if evidence is None:
            raise LiveAuthorityError("authority_evidence_required")
        if evidence.live_epoch != self._live_epoch:
            raise LiveAuthorityError("stale_live_epoch")
        if evidence.risk_policy_epoch != self._risk_policy_epoch:
            raise LiveAuthorityError("stale_risk_policy_epoch")
        if evidence.execution_attestation_id != self._execution_attestation_id:
            raise LiveAuthorityError("stale_execution_attestation")
        if not is_canonical_sha256_reference(evidence.approval_event_hash):
            raise LiveAuthorityError("approval_evidence_required")
        raise LiveAuthorityError("live_locked")
