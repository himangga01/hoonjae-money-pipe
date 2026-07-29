"""Fail-closed bounded-live candidate assembly without live order authority."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol, Self

from money_pipe.audit.anchor import (
    AnchorAction,
    AnchorCoordinator,
    AnchorPermit,
    WormAnchorError,
)
from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc
from money_pipe.promotion.evidence import EvidenceHashes, content_hash
from money_pipe.promotion.gates import GateDecision, PromotionStage
from money_pipe.promotion.live_lock import LiveLock
from money_pipe.promotion.protection_evidence import (
    ProtectionEvidenceDecision,
    ProtectionEvidenceDecisionVerifier,
    ProtectionEvidenceError,
    ProtectionEligibility,
    require_protection_evidence_decision,
)
from money_pipe.promotion.service import PromotionRepository
from money_pipe.promotion.step_up import (
    PromotionStepUpTarget,
    StepUpAuthorization,
    StepUpError,
    StepUpOperation,
    require_step_up_authorization,
)
from money_pipe.security.recovery import (
    RestoreEvaluation,
    RestoreEvidenceError,
    RestoreEvidenceVerifier,
    require_restore_evaluation,
)

_LIVE_ACTIVATION_RECEIPT_SEAL: Final = object()
_LIVE_ACTIVATION_COMMIT_PERMIT_SEAL: Final = object()


class ActivationKind(StrEnum):
    """Independent evidence paths for automated strategies and manual execution."""

    AUTOMATED = "AUTOMATED"
    MANUAL = "MANUAL"


class LiveActivationStatus(StrEnum):
    """Only non-submitting states supported by the current repository."""

    LOCKED = "LOCKED"
    CANDIDATE = "CANDIDATE"


@dataclass(frozen=True, slots=True)
class BoundedLiveActivationRequest:
    """All evidence required to assemble one bounded-live candidate."""

    kind: ActivationKind
    promotion_decision: GateDecision | None
    worm_permit: AnchorPermit | None
    restore_evaluation: RestoreEvaluation | None
    restore_evidence_hash: str | None
    protection_evidence: ProtectionEvidenceDecision | None
    bounded_exposure_usdt: Decimal | None
    step_up_target: PromotionStepUpTarget | None
    step_up_authorization: StepUpAuthorization | None
    prior_candidate_hash: str | None


@dataclass(frozen=True, slots=True)
class BoundedLiveCandidate:
    """Immutable evidence receipt that grants no exchange submission authority."""

    activation_hash: str
    kind: ActivationKind
    promotion_decision_hash: str
    promotion_evidence_hash: str
    retained_hashes: EvidenceHashes
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    approval_event_hash: str
    worm_confirmation_ref: str
    restore_evidence_hash: str
    protection_attestation_hash: str
    bounded_exposure_usdt: Decimal
    step_up_authorization_hash: str
    prior_candidate_hash: str | None
    created_at: datetime
    live_authority_granted: bool = False


@dataclass(frozen=True, slots=True, init=False)
class LiveActivationCommitPermit:
    """Sealed exact-field authority for one durable candidate commit."""

    candidate_hash: str
    promotion_decision_hash: str
    promotion_evidence_hash: str
    worm_confirmation_ref: str
    restore_evidence_hash: str
    protection_attestation_hash: str
    step_up_authorization_hash: str
    prior_candidate_hash: str | None
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise PermissionError("live_activation_commit_permit_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        seal: object,
        issuer_seal: object,
        candidate: BoundedLiveCandidate,
    ) -> Self:
        if seal is not _LIVE_ACTIVATION_COMMIT_PERMIT_SEAL:
            raise PermissionError("live_activation_commit_permit_factory_required")
        values = (
            candidate.activation_hash,
            candidate.promotion_decision_hash,
            candidate.promotion_evidence_hash,
            candidate.worm_confirmation_ref,
            candidate.restore_evidence_hash,
            candidate.protection_attestation_hash,
            candidate.step_up_authorization_hash,
        )
        if any(not is_canonical_sha256_reference(value) for value in values):
            raise ValueError("canonical_live_activation_commit_permit_required")
        if (
            candidate.prior_candidate_hash is not None
            and not is_canonical_sha256_reference(candidate.prior_candidate_hash)
        ):
            raise ValueError("canonical_live_activation_commit_permit_required")
        permit = object.__new__(cls)
        for name, value in (
            ("candidate_hash", candidate.activation_hash),
            ("promotion_decision_hash", candidate.promotion_decision_hash),
            ("promotion_evidence_hash", candidate.promotion_evidence_hash),
            ("worm_confirmation_ref", candidate.worm_confirmation_ref),
            ("restore_evidence_hash", candidate.restore_evidence_hash),
            (
                "protection_attestation_hash",
                candidate.protection_attestation_hash,
            ),
            (
                "step_up_authorization_hash",
                candidate.step_up_authorization_hash,
            ),
            ("prior_candidate_hash", candidate.prior_candidate_hash),
            ("_issuer_seal", issuer_seal),
        ):
            object.__setattr__(permit, name, value)
        return permit


class LiveActivationCommitPermitIssuer:
    """Service-side issuer paired to exactly one durable repository verifier."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, issuer_seal: object) -> None:
        self._issuer_seal = issuer_seal

    def issue(
        self,
        *,
        candidate: BoundedLiveCandidate,
    ) -> LiveActivationCommitPermit:
        return LiveActivationCommitPermit._mint(
            seal=_LIVE_ACTIVATION_COMMIT_PERMIT_SEAL,
            issuer_seal=self._issuer_seal,
            candidate=candidate,
        )


class LiveActivationCommitPermitVerifier:
    """Repository-side verifier for one exact composition-scoped permit."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, issuer_seal: object) -> None:
        self._issuer_seal = issuer_seal

    def verify(
        self,
        permit: object,
        *,
        candidate: BoundedLiveCandidate,
    ) -> LiveActivationCommitPermit:
        expected = (
            candidate.activation_hash,
            candidate.promotion_decision_hash,
            candidate.promotion_evidence_hash,
            candidate.worm_confirmation_ref,
            candidate.restore_evidence_hash,
            candidate.protection_attestation_hash,
            candidate.step_up_authorization_hash,
            candidate.prior_candidate_hash,
        )
        actual = (
            getattr(permit, "candidate_hash", None),
            getattr(permit, "promotion_decision_hash", None),
            getattr(permit, "promotion_evidence_hash", None),
            getattr(permit, "worm_confirmation_ref", None),
            getattr(permit, "restore_evidence_hash", None),
            getattr(permit, "protection_attestation_hash", None),
            getattr(permit, "step_up_authorization_hash", None),
            getattr(permit, "prior_candidate_hash", None),
        )
        if (
            type(permit) is not LiveActivationCommitPermit
            or getattr(permit, "_issuer_seal", None) is not self._issuer_seal
            or actual != expected
        ):
            raise PermissionError(
                "trusted_live_activation_commit_permit_required"
            )
        return permit


@dataclass(frozen=True, slots=True)
class LiveActivationCommitPermitPair:
    issuer: LiveActivationCommitPermitIssuer
    verifier: LiveActivationCommitPermitVerifier


def create_live_activation_commit_permit_pair() -> LiveActivationCommitPermitPair:
    """Create one service/repository commit-authority pair."""
    issuer_seal = object()
    return LiveActivationCommitPermitPair(
        issuer=LiveActivationCommitPermitIssuer(issuer_seal),
        verifier=LiveActivationCommitPermitVerifier(issuer_seal),
    )


@dataclass(frozen=True, slots=True)
class LiveActivationDecision:
    """Candidate outcome plus deterministic missing-evidence explanations."""

    status: LiveActivationStatus
    candidate: BoundedLiveCandidate | None
    missing_evidence: tuple[str, ...]


@dataclass(frozen=True, slots=True, init=False)
class LiveActivationPersistenceReceipt:
    """Trusted receipt for one atomic candidate persist and step-up consume."""

    candidate_hash: str
    authorization_challenge_hash: str
    prior_candidate_hash: str | None
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise PermissionError("live_activation_receipt_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        seal: object,
        issuer_seal: object,
        candidate_hash: str,
        authorization_challenge_hash: str,
        prior_candidate_hash: str | None,
    ) -> Self:
        if seal is not _LIVE_ACTIVATION_RECEIPT_SEAL:
            raise PermissionError("live_activation_receipt_factory_required")
        values = (candidate_hash, authorization_challenge_hash)
        if any(not is_canonical_sha256_reference(value) for value in values):
            raise ValueError("canonical_live_activation_receipt_required")
        if (
            prior_candidate_hash is not None
            and not is_canonical_sha256_reference(prior_candidate_hash)
        ):
            raise ValueError("canonical_live_activation_receipt_required")
        receipt = object.__new__(cls)
        for name, value in (
            ("candidate_hash", candidate_hash),
            ("authorization_challenge_hash", authorization_challenge_hash),
            ("prior_candidate_hash", prior_candidate_hash),
            ("_issuer_seal", issuer_seal),
        ):
            object.__setattr__(receipt, name, value)
        return receipt


class LiveActivationReceiptIssuer:
    """Persistence-adapter side of one trusted receipt pair."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, issuer_seal: object) -> None:
        self._issuer_seal = issuer_seal

    def issue(
        self,
        *,
        candidate_hash: str,
        authorization_challenge_hash: str,
        prior_candidate_hash: str | None,
    ) -> LiveActivationPersistenceReceipt:
        return LiveActivationPersistenceReceipt._mint(
            seal=_LIVE_ACTIVATION_RECEIPT_SEAL,
            issuer_seal=self._issuer_seal,
            candidate_hash=candidate_hash,
            authorization_challenge_hash=authorization_challenge_hash,
            prior_candidate_hash=prior_candidate_hash,
        )


class LiveActivationReceiptVerifier:
    """Service side paired to exactly one durable repository adapter."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, issuer_seal: object) -> None:
        self._issuer_seal = issuer_seal

    def verify(
        self,
        receipt: object,
        *,
        candidate: BoundedLiveCandidate,
        authorization_challenge_hash: str,
    ) -> LiveActivationPersistenceReceipt:
        if (
            type(receipt) is not LiveActivationPersistenceReceipt
            or getattr(receipt, "_issuer_seal", None) is not self._issuer_seal
            or receipt.candidate_hash != candidate.activation_hash
            or receipt.authorization_challenge_hash
            != authorization_challenge_hash
            or receipt.prior_candidate_hash != candidate.prior_candidate_hash
        ):
            raise PermissionError("trusted_live_activation_receipt_required")
        return receipt


@dataclass(frozen=True, slots=True)
class LiveActivationReceiptPair:
    issuer: LiveActivationReceiptIssuer
    verifier: LiveActivationReceiptVerifier


def create_live_activation_receipt_pair() -> LiveActivationReceiptPair:
    """Create one composition-scoped repository/service receipt pair."""
    issuer_seal = object()
    return LiveActivationReceiptPair(
        issuer=LiveActivationReceiptIssuer(issuer_seal),
        verifier=LiveActivationReceiptVerifier(issuer_seal),
    )


class DurableLiveActivationRepository(Protocol):
    """Atomic durable authority for promotion persistence and step-up consumption."""

    def contains_decision(self, decision: GateDecision) -> bool:
        """Return whether the exact approved decision is durably persisted."""
        ...

    def current_candidate(
        self,
    ) -> tuple[BoundedLiveCandidate, LiveActivationPersistenceReceipt] | None:
        """Load the current candidate together with its trusted commit receipt."""
        ...

    def commit_candidate_once(
        self,
        candidate: BoundedLiveCandidate,
        *,
        authorization: StepUpAuthorization,
        commit_permit: LiveActivationCommitPermit,
        authorization_challenge_hash: str,
    ) -> LiveActivationPersistenceReceipt | None:
        """Atomically consume step-up, bind prior candidate, and persist candidate."""
        ...


class LiveActivationService:
    """Join promotion, recovery, protection, approval, and step-up evidence."""

    AUTHORIZATION_MAX_AGE = timedelta(seconds=30)

    __slots__ = (
        "_activation_repository",
        "_anchors",
        "_commit_permit_issuer",
        "_live_lock",
        "_promotion_repository",
        "_protection_evidence_verifier",
        "_receipt_verifier",
        "_restore_evidence_verifier",
    )

    def __init__(
        self,
        *,
        live_lock: LiveLock,
        promotion_repository: PromotionRepository | None = None,
        anchors: AnchorCoordinator | None = None,
        activation_repository: DurableLiveActivationRepository | None = None,
        receipt_verifier: LiveActivationReceiptVerifier | None = None,
        commit_permit_issuer: LiveActivationCommitPermitIssuer | None = None,
        protection_evidence_verifier: (
            ProtectionEvidenceDecisionVerifier | None
        ) = None,
        restore_evidence_verifier: RestoreEvidenceVerifier | None = None,
    ) -> None:
        self._live_lock = live_lock
        self._promotion_repository = promotion_repository
        self._anchors = anchors
        self._activation_repository = activation_repository
        self._receipt_verifier = receipt_verifier
        self._commit_permit_issuer = commit_permit_issuer
        self._protection_evidence_verifier = protection_evidence_verifier
        self._restore_evidence_verifier = restore_evidence_verifier

    @property
    def current_candidate(self) -> BoundedLiveCandidate | None:
        repository = self._activation_repository
        verifier = self._receipt_verifier
        if repository is None or verifier is None:
            return None
        try:
            stored = repository.current_candidate()
        except Exception:
            return None
        if stored is None:
            return None
        if (
            not isinstance(stored, tuple)
            or len(stored) != 2
            or type(stored[0]) is not BoundedLiveCandidate
            or type(stored[1]) is not LiveActivationPersistenceReceipt
        ):
            return None
        candidate, receipt = stored
        try:
            verifier.verify(
                receipt,
                candidate=candidate,
                authorization_challenge_hash=receipt.authorization_challenge_hash,
            )
        except Exception:
            return None
        return candidate

    @property
    def live_send_count(self) -> int:
        """No live sender exists in this workflow."""
        return 0

    def request_candidate(
        self,
        request: BoundedLiveActivationRequest | None,
        *,
        now: datetime,
    ) -> LiveActivationDecision:
        timestamp = ensure_utc(now)
        if request is None:
            return self._reject(("activation_evidence_required",))

        missing = self._missing_evidence(request, timestamp)
        if missing:
            return self._reject(tuple(missing))

        decision = request.promotion_decision
        permit = request.worm_permit
        protection = request.protection_evidence
        target = request.step_up_target
        authorization = request.step_up_authorization
        exposure = request.bounded_exposure_usdt
        restore_hash = request.restore_evidence_hash
        assert decision is not None
        assert permit is not None
        assert protection is not None
        assert target is not None
        assert authorization is not None
        assert exposure is not None
        assert restore_hash is not None
        assert decision.execution_attestation_id is not None
        assert decision.live_epoch is not None
        assert decision.risk_policy_epoch is not None
        assert decision.approval_event_hash is not None
        assert protection.attestation_hash is not None

        try:
            authorization = require_step_up_authorization(
                authorization,
                live_lock=self._live_lock,
            )
        except StepUpError:
            return self._reject(("trusted_step_up_authorization_required",))

        try:
            assert self._anchors is not None
            self._anchors.require_current(permit, AnchorAction.LIVE_EXTERNAL_CHANGE)
        except WormAnchorError:
            return self._reject(("worm_anchor_invalid",))

        authorization_hash = content_hash(
            (
                authorization.challenge_hash,
                authorization.operation,
                authorization.target_hash,
                authorization.verified_at.isoformat(),
            )
        )
        candidate_material = (
            request.kind,
            decision.decision_hash,
            decision.evidence_hash,
            decision.retained_hashes,
            decision.execution_attestation_id,
            decision.live_epoch,
            decision.risk_policy_epoch,
            decision.approval_event_hash,
            permit.confirmation_ref,
            restore_hash,
            protection.attestation_hash,
            exposure,
            authorization_hash,
            request.prior_candidate_hash,
            timestamp.isoformat(),
        )
        candidate = BoundedLiveCandidate(
            activation_hash=content_hash(candidate_material),
            kind=request.kind,
            promotion_decision_hash=decision.decision_hash,
            promotion_evidence_hash=decision.evidence_hash,
            retained_hashes=decision.retained_hashes,
            execution_attestation_id=decision.execution_attestation_id,
            live_epoch=decision.live_epoch,
            risk_policy_epoch=decision.risk_policy_epoch,
            approval_event_hash=decision.approval_event_hash,
            worm_confirmation_ref=permit.confirmation_ref,
            restore_evidence_hash=restore_hash,
            protection_attestation_hash=protection.attestation_hash,
            bounded_exposure_usdt=exposure,
            step_up_authorization_hash=authorization_hash,
            prior_candidate_hash=request.prior_candidate_hash,
            created_at=timestamp,
        )
        repository = self._activation_repository
        verifier = self._receipt_verifier
        commit_permit_issuer = self._commit_permit_issuer
        assert repository is not None
        assert verifier is not None
        assert commit_permit_issuer is not None
        try:
            commit_permit = commit_permit_issuer.issue(candidate=candidate)
            receipt = repository.commit_candidate_once(
                candidate,
                authorization=authorization,
                commit_permit=commit_permit,
                authorization_challenge_hash=authorization.challenge_hash,
            )
        except Exception:
            return self._reject(("durable_live_activation_repository_unavailable",))
        if receipt is None:
            return self._reject(("step_up_authorization_replayed",))
        try:
            verifier.verify(
                receipt,
                candidate=candidate,
                authorization_challenge_hash=authorization.challenge_hash,
            )
            stored = repository.current_candidate()
            if (
                stored is None
                or not isinstance(stored, tuple)
                or len(stored) != 2
                or stored[0] != candidate
            ):
                raise PermissionError("candidate_not_durably_persisted")
            verifier.verify(
                stored[1],
                candidate=candidate,
                authorization_challenge_hash=authorization.challenge_hash,
            )
        except Exception:
            return self._reject(("trusted_live_activation_receipt_required",))
        self._live_lock.mark_candidate("bounded_live_activation_candidate")
        return LiveActivationDecision(
            status=LiveActivationStatus.CANDIDATE,
            candidate=candidate,
            missing_evidence=(),
        )

    def _missing_evidence(
        self,
        request: BoundedLiveActivationRequest,
        now: datetime,
    ) -> list[str]:
        missing: list[str] = []
        repository = self._activation_repository
        verifier = self._receipt_verifier
        commit_permit_issuer = self._commit_permit_issuer
        if (
            repository is None
            or verifier is None
            or commit_permit_issuer is None
        ):
            missing.append("durable_live_activation_repository_required")
        decision = request.promotion_decision
        if decision is None:
            missing.append("promotion_evidence_required")
        else:
            persisted = False
            if repository is not None:
                try:
                    persisted = repository.contains_decision(decision)
                except Exception:
                    missing.append(
                        "durable_live_activation_repository_unavailable"
                    )
            if (
                not decision.eligible
                or decision.stage is not PromotionStage.BOUNDED_LIVE_CANDIDATE
                or not persisted
            ):
                missing.append("approved_persisted_promotion_required")
            expected_type = (
                "AUTOMATED_STRATEGY"
                if request.kind is ActivationKind.AUTOMATED
                else "MANUAL_LIVE_ENGINE"
            )
            if decision.decision_type != expected_type:
                missing.append("matching_promotion_path_required")
            if (
                decision.execution_attestation_id
                != self._live_lock.execution_attestation_id
            ):
                missing.append("current_attestation_required")
            if (
                decision.live_epoch != self._live_lock.live_epoch
                or decision.risk_policy_epoch != self._live_lock.risk_policy_epoch
            ):
                missing.append("current_epochs_required")

        if request.worm_permit is None or self._anchors is None:
            missing.append("worm_anchor_required")
        elif request.worm_permit.action is not AnchorAction.LIVE_EXTERNAL_CHANGE:
            missing.append("worm_live_change_anchor_required")

        restore = request.restore_evaluation
        if restore is None:
            missing.append("restore_evidence_required")
        elif request.restore_evidence_hash is None:
            missing.append("restore_evidence_hash_required")
        elif self._restore_evidence_verifier is None:
            missing.append("trusted_restore_evaluation_required")
        else:
            try:
                restore = require_restore_evaluation(
                    restore,
                    evidence_hash=request.restore_evidence_hash,
                    verifier=self._restore_evidence_verifier,
                )
            except RestoreEvidenceError as error:
                missing.append(str(error))
            else:
                if (
                    not restore.rpo_target_met
                    or not restore.rto_target_met
                    or restore.audit_gap_latched
                    or restore.live_state != "LOCKED"
                ):
                    missing.append("restore_drill_failed")

        protection = request.protection_evidence
        if protection is None:
            missing.append("atomic_protection_evidence_required")
        elif self._protection_evidence_verifier is None:
            missing.append("trusted_protection_evidence_required")
        else:
            try:
                protection = require_protection_evidence_decision(
                    protection,
                    verifier=self._protection_evidence_verifier,
                )
            except ProtectionEvidenceError:
                missing.append("trusted_protection_evidence_required")
            else:
                if (
                    protection.eligibility
                    is not ProtectionEligibility.LIVE_EVIDENCE_ELIGIBLE
                    or protection.attestation_hash is None
                    or not is_canonical_sha256_reference(protection.attestation_hash)
                    or protection.live_authority_granted
                ):
                    missing.append("verified_atomic_protection_required")

        exposure = request.bounded_exposure_usdt
        if (
            exposure is None
            or not isinstance(exposure, Decimal)
            or not exposure.is_finite()
            or exposure <= 0
        ):
            missing.append("bounded_exposure_required")
        elif (
            decision is not None
            and request.kind is ActivationKind.AUTOMATED
            and decision.bounded_exposure_usdt != exposure
        ):
            missing.append("promotion_exposure_binding_mismatch")

        target = request.step_up_target
        if target is None:
            missing.append("step_up_target_required")
        authorization = request.step_up_authorization
        if authorization is None:
            missing.append("fresh_step_up_authorization_required")
        else:
            try:
                authorization = require_step_up_authorization(
                    authorization,
                    live_lock=self._live_lock,
                )
            except StepUpError:
                missing.append("trusted_step_up_authorization_required")

        if (
            decision is not None
            and exposure is not None
            and target is not None
            and authorization is not None
        ):
            missing.extend(
                self._step_up_missing(
                    request=request,
                    decision=decision,
                    target=target,
                    authorization=authorization,
                    exposure=exposure,
                    now=now,
                )
            )
        return list(dict.fromkeys(missing))

    def _step_up_missing(
        self,
        *,
        request: BoundedLiveActivationRequest,
        decision: GateDecision,
        target: PromotionStepUpTarget,
        authorization: StepUpAuthorization,
        exposure: Decimal,
        now: datetime,
    ) -> list[str]:
        missing: list[str] = []
        current = self.current_candidate
        expected_operation = (
            StepUpOperation.LIVE_UNLOCK
            if current is None
            else StepUpOperation.RISK_LIMIT_INCREASE
        )
        expected_current_exposure = (
            Decimal("0") if current is None else current.bounded_exposure_usdt
        )
        if current is None:
            if request.prior_candidate_hash is not None:
                missing.append("unexpected_prior_candidate")
        else:
            if request.prior_candidate_hash != current.activation_hash:
                missing.append("current_candidate_binding_required")
            if exposure <= current.bounded_exposure_usdt:
                missing.append("bounded_exposure_increase_required")
            if (
                decision.decision_hash == current.promotion_decision_hash
                or decision.approval_event_hash == current.approval_event_hash
            ):
                missing.append("risk_increase_repromotion_required")

        if (
            target.operation is not expected_operation
            or target.execution_attestation_id != decision.execution_attestation_id
            or target.promotion_decision_hash != decision.decision_hash
            or target.approval_event_hash != decision.approval_event_hash
            or target.risk_policy_hash != decision.retained_hashes.risk_policy_hash
            or target.live_epoch != decision.live_epoch
            or target.risk_policy_epoch != decision.risk_policy_epoch
            or target.current_exposure_usdt != expected_current_exposure
            or target.requested_exposure_usdt != exposure
        ):
            missing.append("step_up_binding_mismatch")
        if (
            authorization.operation is not expected_operation
            or authorization.target_hash != target.target_hash
        ):
            missing.append("step_up_authorization_mismatch")
        try:
            verified_at = ensure_utc(authorization.verified_at)
        except (TypeError, ValueError):
            missing.append("fresh_step_up_authorization_required")
        else:
            age = now - verified_at
            if age < timedelta(0) or age >= self.AUTHORIZATION_MAX_AGE:
                missing.append("fresh_step_up_authorization_required")
        return missing

    def _reject(self, missing: tuple[str, ...]) -> LiveActivationDecision:
        current = self.current_candidate
        return LiveActivationDecision(
            status=(
                LiveActivationStatus.CANDIDATE
                if current is not None
                else LiveActivationStatus.LOCKED
            ),
            candidate=current,
            missing_evidence=missing,
        )
