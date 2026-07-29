"""Promotion orchestration with append-only decisions and testnet activations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from money_pipe.config import Environment
from money_pipe.domain.values import ensure_utc
from money_pipe.execution.automation import (
    ActiveAutomation,
    AutomatedIntent,
    AutomatedIntentRequest,
    AutomationScheduler,
    ImmutableStrategyArtifact,
)
from money_pipe.promotion.authority import (
    PromotionEvidenceAuthorityError,
    PromotionEvidenceVerifier,
)
from money_pipe.promotion.demotion import DemotionAction, DemotionDecision
from money_pipe.promotion.evidence import (
    AutomatedPromotionEvidence,
    EvidenceHashes,
    ManualPromotionEvidence,
    content_hash,
)
from money_pipe.promotion.gates import (
    AutomatedPromotionGate,
    GateDecision,
    PromotionStage,
)
from money_pipe.promotion.live_lock import LiveAuthorityError, LiveLock


class PromotionServiceError(PermissionError):
    """Fail-closed promotion or activation rejection."""


@dataclass(frozen=True, slots=True)
class PersistedPromotionDecision:
    """Append-only promotion decision record."""

    decision: GateDecision
    decided_at: datetime
    authoritative_evidence: (
        AutomatedPromotionEvidence | ManualPromotionEvidence | None
    ) = None


@dataclass(frozen=True, slots=True)
class ActivationRecord:
    """Persisted strategy, RiskPolicy, mode, and data provenance."""

    activation_hash: str
    artifact_hash: str
    environment: Environment
    hashes: EvidenceHashes
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    promotion_decision_hash: str
    activated_at: datetime
    rollback: bool
    artifact: ImmutableStrategyArtifact


@dataclass(frozen=True, slots=True)
class AutomationLifecycleEvent:
    """Append-only activation, stop, rollback, halt, or demotion event."""

    action: str
    activation_hash: str | None
    environment: Environment
    recorded_at: datetime
    reason: str | None


@dataclass(frozen=True, slots=True)
class AutomationTransitionRequest:
    """Durable desired-state command applied idempotently by the scheduler."""

    action: str
    activation_hash: str | None
    environment: Environment
    requested_at: datetime
    reason: str | None

    @property
    def transition_ref(self) -> str:
        return content_hash(
            (
                "AUTOMATION_TRANSITION_V1",
                self.action,
                self.activation_hash,
                self.environment,
                self.requested_at.isoformat(),
                self.reason,
            )
        )


class PromotionRepository(Protocol):
    """Durable append-only persistence port for promotion workflows."""

    def append_decision(self, record: PersistedPromotionDecision) -> None:
        ...

    def append_activation(self, record: ActivationRecord) -> None:
        ...

    def append_lifecycle(self, record: AutomationLifecycleEvent) -> None:
        ...

    def commit_activation(
        self,
        activation: ActivationRecord,
        lifecycle: AutomationLifecycleEvent,
    ) -> None:
        ...

    def request_activation(
        self,
        activation: ActivationRecord,
        transition: AutomationTransitionRequest,
    ) -> None:
        ...

    def request_inactive(self, transition: AutomationTransitionRequest) -> None:
        ...

    def mark_transition_applied(
        self,
        transition: AutomationTransitionRequest,
        lifecycle: AutomationLifecycleEvent,
    ) -> None:
        ...

    def current_desired_activation(self) -> ActivationRecord | None:
        ...

    def contains_decision(self, decision: GateDecision) -> bool:
        ...

    def contains_activation_target(
        self,
        *,
        artifact_hash: str,
        promotion_decision_hash: str,
    ) -> bool:
        ...

    def contains_decision_hash(self, decision_hash: str) -> bool:
        ...

    def contains_activation_hash(self, activation_hash: str) -> bool:
        ...


class InMemoryPromotionRepository:
    """Explicit offline adapter implementing the durable desired-state contract."""

    __slots__ = (
        "_applied_transition_refs",
        "_desired_activation_hash",
        "activations",
        "decisions",
        "lifecycle_events",
        "transition_requests",
    )

    def __init__(self) -> None:
        self.decisions: list[PersistedPromotionDecision] = []
        self.activations: list[ActivationRecord] = []
        self.lifecycle_events: list[AutomationLifecycleEvent] = []
        self.transition_requests: list[AutomationTransitionRequest] = []
        self._applied_transition_refs: set[str] = set()
        self._desired_activation_hash: str | None = None

    def append_decision(self, record: PersistedPromotionDecision) -> None:
        self.decisions.append(record)

    def append_activation(self, record: ActivationRecord) -> None:
        self.activations.append(record)

    def append_lifecycle(self, record: AutomationLifecycleEvent) -> None:
        self.lifecycle_events.append(record)

    def commit_activation(
        self,
        activation: ActivationRecord,
        lifecycle: AutomationLifecycleEvent,
    ) -> None:
        activation_count = len(self.activations)
        lifecycle_count = len(self.lifecycle_events)
        try:
            self.append_activation(activation)
            self.append_lifecycle(lifecycle)
            self._desired_activation_hash = activation.activation_hash
        except BaseException:
            del self.activations[activation_count:]
            del self.lifecycle_events[lifecycle_count:]
            raise

    def request_activation(
        self,
        activation: ActivationRecord,
        transition: AutomationTransitionRequest,
    ) -> None:
        activation_count = len(self.activations)
        transition_count = len(self.transition_requests)
        previous_desired = self._desired_activation_hash
        try:
            self.append_activation(activation)
            self.transition_requests.append(transition)
            self._desired_activation_hash = activation.activation_hash
        except BaseException:
            del self.activations[activation_count:]
            del self.transition_requests[transition_count:]
            self._desired_activation_hash = previous_desired
            raise

    def request_inactive(self, transition: AutomationTransitionRequest) -> None:
        self.transition_requests.append(transition)
        self._desired_activation_hash = None

    def mark_transition_applied(
        self,
        transition: AutomationTransitionRequest,
        lifecycle: AutomationLifecycleEvent,
    ) -> None:
        transition_ref = transition.transition_ref
        if transition_ref in self._applied_transition_refs:
            return
        lifecycle_count = len(self.lifecycle_events)
        try:
            self.append_lifecycle(lifecycle)
        except BaseException:
            del self.lifecycle_events[lifecycle_count:]
            raise
        self._applied_transition_refs.add(transition_ref)

    def current_desired_activation(self) -> ActivationRecord | None:
        desired_hash = self._desired_activation_hash
        if desired_hash is None:
            return None
        return next(
            (
                record
                for record in reversed(self.activations)
                if record.activation_hash == desired_hash
            ),
            None,
        )

    def contains_decision(self, decision: GateDecision) -> bool:
        return any(record.decision == decision for record in self.decisions)

    def contains_activation_target(
        self,
        *,
        artifact_hash: str,
        promotion_decision_hash: str,
    ) -> bool:
        return any(
            record.artifact_hash == artifact_hash
            and record.promotion_decision_hash == promotion_decision_hash
            for record in self.activations
        )

    def contains_decision_hash(self, decision_hash: str) -> bool:
        return any(
            record.decision.decision_hash == decision_hash
            for record in self.decisions
        )

    def contains_activation_hash(self, activation_hash: str) -> bool:
        return any(
            record.activation_hash == activation_hash
            for record in self.activations
        )


class PromotionService:
    """Evaluate, activate, stop, roll back, and invalidate promotions."""

    __slots__ = (
        "_gate",
        "_evidence_verifier",
        "_live_lock",
        "_repository",
        "_scheduler",
        "_scheduler_capability",
    )

    def __init__(
        self,
        live_lock: LiveLock,
        scheduler: AutomationScheduler,
        repository: PromotionRepository,
        gate: AutomatedPromotionGate | None = None,
        evidence_verifier: PromotionEvidenceVerifier | None = None,
    ) -> None:
        self._live_lock = live_lock
        self._scheduler = scheduler
        self._repository = repository
        self._gate = gate or AutomatedPromotionGate()
        self._evidence_verifier = evidence_verifier
        self._scheduler_capability = object()
        self._scheduler._bind_service(self._scheduler_capability)
        self._reconcile_scheduler_from_repository()

    def evaluate_automated(
        self,
        evidence_receipt: object,
        *,
        target: PromotionStage,
        now: datetime,
    ) -> GateDecision:
        ensure_utc(now)
        verifier = self._evidence_verifier
        if verifier is None:
            raise PromotionServiceError(
                "trusted_promotion_evidence_receipt_required"
            )
        try:
            evidence = verifier.verify_automated(evidence_receipt)
        except PromotionEvidenceAuthorityError:
            raise PromotionServiceError(
                "trusted_promotion_evidence_receipt_required"
            ) from None
        decision = self._gate.evaluate(evidence, target=target)
        self._repository.append_decision(
            PersistedPromotionDecision(
                decision,
                now,
                authoritative_evidence=evidence,
            )
        )
        return decision

    def activate_testnet(
        self,
        decision: GateDecision,
        artifact: ImmutableStrategyArtifact,
        *,
        now: datetime,
        rollback: bool = False,
    ) -> ActiveAutomation:
        ensure_utc(now)
        self._require_persisted_decision(decision)
        if not decision.eligible or decision.stage is not PromotionStage.TESTNET_CANDIDATE:
            raise PromotionServiceError("approved_testnet_candidate_required")
        if artifact.environment is not Environment.TESTNET:
            raise PromotionServiceError("testnet_only")
        if artifact.hashes != decision.retained_hashes:
            raise PromotionServiceError("promotion_evidence_changed")
        if (
            decision.execution_attestation_id is not None
            and artifact.execution_attestation_id != decision.execution_attestation_id
        ):
            raise PromotionServiceError("execution_attestation_changed")
        if (
            decision.live_epoch is not None
            and decision.risk_policy_epoch is not None
            and (
                artifact.live_epoch != decision.live_epoch
                or artifact.risk_policy_epoch != decision.risk_policy_epoch
            )
        ):
            raise PromotionServiceError("promotion_epochs_changed")
        if artifact.execution_attestation_id != self._live_lock.execution_attestation_id:
            raise PromotionServiceError("current_attestation_required")
        if (
            artifact.live_epoch != self._live_lock.live_epoch
            or artifact.risk_policy_epoch != self._live_lock.risk_policy_epoch
        ):
            raise PromotionServiceError("current_epochs_required")
        if (
            decision.bounded_exposure_usdt is not None
            and artifact.max_intent_exposure_usdt > decision.bounded_exposure_usdt
        ):
            raise PromotionServiceError("activation_exposure_exceeds_evidence")
        active = self._scheduler.preview_activation(
            artifact,
            promotion_decision_hash=decision.decision_hash,
            now=now,
        )
        action = "ROLLBACK" if rollback else "ACTIVATE"
        activation = ActivationRecord(
            activation_hash=active.activation_hash,
            artifact_hash=artifact.artifact_hash,
            environment=artifact.environment,
            hashes=artifact.hashes,
            execution_attestation_id=artifact.execution_attestation_id,
            live_epoch=artifact.live_epoch,
            risk_policy_epoch=artifact.risk_policy_epoch,
            promotion_decision_hash=decision.decision_hash,
            activated_at=now,
            rollback=rollback,
            artifact=artifact,
        )
        transition = AutomationTransitionRequest(
            action=action,
            activation_hash=active.activation_hash,
            environment=Environment.TESTNET,
            requested_at=now,
            reason=None,
        )
        lifecycle = AutomationLifecycleEvent(
            action=action,
            activation_hash=active.activation_hash,
            environment=Environment.TESTNET,
            recorded_at=now,
            reason=None,
        )
        self._repository.request_activation(activation, transition)
        try:
            applied = self._scheduler.activate(
                artifact,
                promotion_decision_hash=decision.decision_hash,
                now=now,
                _capability=self._scheduler_capability,
            )
            self._repository.mark_transition_applied(
                transition,
                lifecycle,
            )
        except BaseException:
            self._scheduler.stop(_capability=self._scheduler_capability)
            raise
        return applied

    def rollback_testnet(
        self,
        decision: GateDecision,
        artifact: ImmutableStrategyArtifact,
        *,
        now: datetime,
    ) -> ActiveAutomation:
        """Roll back only to another independently approved immutable artifact."""
        current = self._scheduler.active
        if current is None:
            raise PromotionServiceError("active_testnet_required_for_rollback")
        if current.artifact.artifact_hash == artifact.artifact_hash:
            raise PromotionServiceError("rollback_target_is_current")
        if not self._repository.contains_activation_target(
            artifact_hash=artifact.artifact_hash,
            promotion_decision_hash=decision.decision_hash,
        ):
            raise PromotionServiceError("rollback_target_not_previously_activated")
        return self.activate_testnet(decision, artifact, now=now, rollback=True)

    def stop(self, *, now: datetime) -> ActiveAutomation | None:
        ensure_utc(now)
        previous = self._scheduler.active
        transition = AutomationTransitionRequest(
            action="STOP",
            activation_hash=(previous.activation_hash if previous is not None else None),
            environment=Environment.TESTNET,
            requested_at=now,
            reason="user_stop",
        )
        lifecycle = AutomationLifecycleEvent(
            action="STOP",
            activation_hash=(previous.activation_hash if previous is not None else None),
            environment=Environment.TESTNET,
            recorded_at=now,
            reason="user_stop",
        )
        self._repository.request_inactive(transition)
        self._scheduler.stop(_capability=self._scheduler_capability)
        self._repository.mark_transition_applied(transition, lifecycle)
        return previous

    def create_automated_intent(
        self,
        request: AutomatedIntentRequest,
        *,
        now: datetime,
    ) -> AutomatedIntent:
        """Create only under the current persisted activation authority."""
        ensure_utc(now)
        active = self._scheduler.active
        if active is None:
            raise PromotionServiceError("testnet_automation_not_active")
        artifact = active.artifact
        current_binding = (
            artifact.execution_attestation_id
            == self._live_lock.execution_attestation_id
            and artifact.live_epoch == self._live_lock.live_epoch
            and artifact.risk_policy_epoch == self._live_lock.risk_policy_epoch
            and self._repository.contains_decision_hash(
                active.promotion_decision_hash
            )
            and self._repository.contains_activation_hash(
                active.activation_hash
            )
        )
        if not current_binding:
            self._scheduler.stop(_capability=self._scheduler_capability)
            if (
                artifact.live_epoch == self._live_lock.live_epoch
                and artifact.risk_policy_epoch == self._live_lock.risk_policy_epoch
            ):
                self._live_lock.relock("promotion_binding_changed")
            raise PromotionServiceError("repromotion_required")
        return self._scheduler.create_intent(
            request,
            now=now,
            _capability=self._scheduler_capability,
        )

    def mark_bounded_live_candidate(
        self,
        decision: GateDecision,
        *,
        now: datetime,
    ) -> None:
        ensure_utc(now)
        self._require_persisted_decision(decision)
        if (
            not decision.eligible
            or decision.stage is not PromotionStage.BOUNDED_LIVE_CANDIDATE
        ):
            raise PromotionServiceError("approved_bounded_live_candidate_required")
        if decision.execution_attestation_id != self._live_lock.execution_attestation_id:
            raise PromotionServiceError("current_attestation_required")
        if (
            decision.live_epoch != self._live_lock.live_epoch
            or decision.risk_policy_epoch != self._live_lock.risk_policy_epoch
        ):
            raise PromotionServiceError("current_epochs_required")
        self._live_lock.mark_candidate("bounded_live_evidence_candidate")

    def revalidate_candidate(
        self,
        decision: GateDecision,
        current: AutomatedPromotionEvidence,
    ) -> bool:
        validation = self._gate.validate_existing(decision, current)
        if validation.valid:
            return True
        self._scheduler.stop(_capability=self._scheduler_capability)
        self._live_lock.relock("promotion_binding_changed")
        return False

    def apply_demotion(
        self,
        decision: DemotionDecision,
        *,
        now: datetime,
    ) -> None:
        ensure_utc(now)
        if decision.action is DemotionAction.KEEP:
            return
        active = self._scheduler.active
        transition = AutomationTransitionRequest(
            action=decision.action.value,
            activation_hash=(active.activation_hash if active is not None else None),
            environment=Environment.TESTNET,
            requested_at=now,
            reason=decision.reason,
        )
        lifecycle = AutomationLifecycleEvent(
            action=decision.action.value,
            activation_hash=(active.activation_hash if active is not None else None),
            environment=Environment.TESTNET,
            recorded_at=now,
            reason=decision.reason,
        )
        self._repository.request_inactive(transition)
        self._scheduler.stop(_capability=self._scheduler_capability)
        self._repository.mark_transition_applied(transition, lifecycle)
        try:
            self._live_lock.relock(f"promotion_{decision.action.value.lower()}")
        except LiveAuthorityError:
            self._live_lock.relock("promotion_halt")

    def _require_persisted_decision(self, decision: GateDecision) -> None:
        if not self._repository.contains_decision(decision):
            raise PromotionServiceError("persisted_promotion_decision_required")

    def _reconcile_scheduler_from_repository(self) -> None:
        """Replay the persisted desired state into one recreated scheduler."""
        desired = self._repository.current_desired_activation()
        if desired is None:
            self._scheduler.stop(_capability=self._scheduler_capability)
            return
        if (
            desired.execution_attestation_id
            != self._live_lock.execution_attestation_id
            or desired.live_epoch != self._live_lock.live_epoch
            or desired.risk_policy_epoch != self._live_lock.risk_policy_epoch
            or not self._repository.contains_decision_hash(
                desired.promotion_decision_hash
            )
        ):
            self._scheduler.stop(_capability=self._scheduler_capability)
            return
        self._scheduler.activate(
            desired.artifact,
            promotion_decision_hash=desired.promotion_decision_hash,
            now=desired.activated_at,
            _capability=self._scheduler_capability,
        )
