"""Promotion orchestration with append-only decisions and testnet activations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from money_pipe.config import Environment
from money_pipe.domain.values import ensure_utc
from money_pipe.execution.automation import (
    ActiveAutomation,
    AutomationScheduler,
    ImmutableStrategyArtifact,
)
from money_pipe.promotion.demotion import DemotionAction, DemotionDecision
from money_pipe.promotion.evidence import AutomatedPromotionEvidence, EvidenceHashes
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


@dataclass(frozen=True, slots=True)
class ActivationRecord:
    """Persisted strategy, RiskPolicy, mode, and data provenance."""

    activation_hash: str
    environment: Environment
    hashes: EvidenceHashes
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    promotion_decision_hash: str
    activated_at: datetime
    rollback: bool


@dataclass(frozen=True, slots=True)
class AutomationLifecycleEvent:
    """Append-only activation, stop, rollback, halt, or demotion event."""

    action: str
    activation_hash: str | None
    environment: Environment
    recorded_at: datetime
    reason: str | None


class PromotionRepository(Protocol):
    """Durable append-only persistence port for promotion workflows."""

    def append_decision(self, record: PersistedPromotionDecision) -> None:
        ...

    def append_activation(self, record: ActivationRecord) -> None:
        ...

    def append_lifecycle(self, record: AutomationLifecycleEvent) -> None:
        ...

    def contains_decision(self, decision: GateDecision) -> bool:
        ...


class InMemoryPromotionRepository:
    """Deterministic adapter used until the application supplies PostgreSQL."""

    __slots__ = ("decisions", "activations", "lifecycle_events")

    def __init__(self) -> None:
        self.decisions: list[PersistedPromotionDecision] = []
        self.activations: list[ActivationRecord] = []
        self.lifecycle_events: list[AutomationLifecycleEvent] = []

    def append_decision(self, record: PersistedPromotionDecision) -> None:
        self.decisions.append(record)

    def append_activation(self, record: ActivationRecord) -> None:
        self.activations.append(record)

    def append_lifecycle(self, record: AutomationLifecycleEvent) -> None:
        self.lifecycle_events.append(record)

    def contains_decision(self, decision: GateDecision) -> bool:
        return any(record.decision == decision for record in self.decisions)


class PromotionService:
    """Evaluate, activate, stop, roll back, and invalidate promotions."""

    __slots__ = ("_gate", "_live_lock", "_repository", "_scheduler")

    def __init__(
        self,
        live_lock: LiveLock,
        scheduler: AutomationScheduler,
        repository: PromotionRepository,
        gate: AutomatedPromotionGate | None = None,
    ) -> None:
        self._live_lock = live_lock
        self._scheduler = scheduler
        self._repository = repository
        self._gate = gate or AutomatedPromotionGate()

    def evaluate_automated(
        self,
        evidence: AutomatedPromotionEvidence,
        *,
        target: PromotionStage,
        now: datetime,
    ) -> GateDecision:
        ensure_utc(now)
        decision = self._gate.evaluate(evidence, target=target)
        self._repository.append_decision(PersistedPromotionDecision(decision, now))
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
        active = self._scheduler.activate(
            artifact,
            promotion_decision_hash=decision.decision_hash,
            now=now,
        )
        self._repository.append_activation(
            ActivationRecord(
                activation_hash=active.activation_hash,
                environment=artifact.environment,
                hashes=artifact.hashes,
                execution_attestation_id=artifact.execution_attestation_id,
                live_epoch=artifact.live_epoch,
                risk_policy_epoch=artifact.risk_policy_epoch,
                promotion_decision_hash=decision.decision_hash,
                activated_at=now,
                rollback=rollback,
            )
        )
        self._repository.append_lifecycle(
            AutomationLifecycleEvent(
                action="ROLLBACK" if rollback else "ACTIVATE",
                activation_hash=active.activation_hash,
                environment=Environment.TESTNET,
                recorded_at=now,
                reason=None,
            )
        )
        return active

    def rollback_testnet(
        self,
        decision: GateDecision,
        artifact: ImmutableStrategyArtifact,
        *,
        now: datetime,
    ) -> ActiveAutomation:
        """Roll back only to another independently approved immutable artifact."""
        self._scheduler.stop()
        return self.activate_testnet(decision, artifact, now=now, rollback=True)

    def stop(self, *, now: datetime) -> ActiveAutomation | None:
        ensure_utc(now)
        previous = self._scheduler.stop()
        self._repository.append_lifecycle(
            AutomationLifecycleEvent(
                action="STOP",
                activation_hash=(
                    previous.activation_hash if previous is not None else None
                ),
                environment=Environment.TESTNET,
                recorded_at=now,
                reason="user_stop",
            )
        )
        return previous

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
        self._scheduler.stop()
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
        active = self._scheduler.stop()
        self._repository.append_lifecycle(
            AutomationLifecycleEvent(
                action=decision.action.value,
                activation_hash=(
                    active.activation_hash if active is not None else None
                ),
                environment=Environment.TESTNET,
                recorded_at=now,
                reason=decision.reason,
            )
        )
        try:
            self._live_lock.relock(f"promotion_{decision.action.value.lower()}")
        except LiveAuthorityError:
            self._live_lock.relock("promotion_halt")

    def _require_persisted_decision(self, decision: GateDecision) -> None:
        if not self._repository.contains_decision(decision):
            raise PromotionServiceError("persisted_promotion_decision_required")
