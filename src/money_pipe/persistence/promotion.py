"""PostgreSQL/SQLAlchemy-backed promotion evidence and desired-state repository."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from money_pipe.config import Environment
from money_pipe.domain.values import canonical_decimal_text, ensure_utc
from money_pipe.execution.automation import ImmutableStrategyArtifact
from money_pipe.persistence.models import (
    AutomationActivationRow,
    AutomationDesiredStateRow,
    AutomationLifecycleRow,
    AutomationTransitionRow,
    DurablePromotionDecisionRow,
    PromotionEvidenceSnapshotRow,
)
from money_pipe.promotion.evidence import (
    AutomatedPromotionEvidence,
    EvidenceHashes,
    ManualPromotionEvidence,
    content_hash,
)
from money_pipe.promotion.gates import GateDecision, PromotionStage
from money_pipe.promotion.service import (
    ActivationRecord,
    AutomationLifecycleEvent,
    AutomationTransitionRequest,
    PersistedPromotionDecision,
)


class PromotionPersistenceError(RuntimeError):
    """A promotion record is absent, forged, conflicting, or unavailable."""


class SqlAlchemyPromotionRepository:
    """Persist authoritative evidence and replayable scheduler desired state."""

    __slots__ = ("_sessions",)

    def __init__(self, sessions: Callable[[], Session]) -> None:
        if not callable(sessions):
            raise TypeError("promotion_session_factory_required")
        self._sessions = sessions

    def append_decision(self, record: PersistedPromotionDecision) -> None:
        if not isinstance(record, PersistedPromotionDecision):
            raise PromotionPersistenceError("promotion_decision_record_required")
        evidence = record.authoritative_evidence
        decision = record.decision
        if not isinstance(
            evidence,
            (AutomatedPromotionEvidence, ManualPromotionEvidence),
        ):
            raise PromotionPersistenceError(
                "authoritative_promotion_evidence_required"
            )
        if (
            evidence.content_hash != decision.evidence_hash
            or evidence.hashes != decision.retained_hashes
            or not _decision_hash_matches(decision)
        ):
            raise PromotionPersistenceError(
                "authoritative_promotion_evidence_required"
            )
        decided_at = ensure_utc(record.decided_at)
        evidence_json = _canonical_json(evidence)
        decision_json = _canonical_json(decision)
        evidence_type = (
            "AUTOMATED"
            if isinstance(evidence, AutomatedPromotionEvidence)
            else "MANUAL"
        )
        try:
            with self._sessions() as session, session.begin():
                evidence_row = session.get(
                    PromotionEvidenceSnapshotRow,
                    decision.evidence_hash,
                )
                if evidence_row is None:
                    session.add(
                        PromotionEvidenceSnapshotRow(
                            evidence_hash=decision.evidence_hash,
                            evidence_type=evidence_type,
                            canonical_json=evidence_json,
                            dataset_hash=evidence.hashes.dataset_hash,
                            strategy_hash=evidence.hashes.strategy_hash,
                            risk_policy_hash=evidence.hashes.risk_policy_hash,
                            scorecard_hash=evidence.hashes.scorecard_hash,
                            created_at=decided_at,
                        )
                    )
                elif (
                    evidence_row.canonical_json != evidence_json
                    or evidence_row.evidence_type != evidence_type
                ):
                    raise PromotionPersistenceError(
                        "promotion_evidence_identity_conflict"
                    )
                decision_row = session.get(
                    DurablePromotionDecisionRow,
                    decision.decision_hash,
                )
                if decision_row is None:
                    session.add(
                        DurablePromotionDecisionRow(
                            decision_hash=decision.decision_hash,
                            evidence_hash=decision.evidence_hash,
                            canonical_json=decision_json,
                            stage=decision.stage.value,
                            eligible=decision.eligible,
                            execution_attestation_id=(
                                decision.execution_attestation_id
                            ),
                            live_epoch=decision.live_epoch,
                            risk_policy_epoch=decision.risk_policy_epoch,
                            decided_at=decided_at,
                        )
                    )
                elif (
                    decision_row.canonical_json != decision_json
                    or decision_row.evidence_hash != decision.evidence_hash
                ):
                    raise PromotionPersistenceError(
                        "promotion_decision_identity_conflict"
                    )
        except PromotionPersistenceError:
            raise
        except SQLAlchemyError:
            raise PromotionPersistenceError(
                "promotion_repository_unavailable"
            ) from None

    def append_activation(self, record: ActivationRecord) -> None:
        raise PromotionPersistenceError("durable_transition_request_required")

    def append_lifecycle(self, record: AutomationLifecycleEvent) -> None:
        raise PromotionPersistenceError("durable_transition_request_required")

    def commit_activation(
        self,
        activation: ActivationRecord,
        lifecycle: AutomationLifecycleEvent,
    ) -> None:
        transition = AutomationTransitionRequest(
            action=lifecycle.action,
            activation_hash=activation.activation_hash,
            environment=lifecycle.environment,
            requested_at=lifecycle.recorded_at,
            reason=lifecycle.reason,
        )
        self.request_activation(activation, transition)
        self.mark_transition_applied(transition, lifecycle)

    def request_activation(
        self,
        activation: ActivationRecord,
        transition: AutomationTransitionRequest,
    ) -> None:
        _require_activation_binding(activation, transition)
        artifact_json = _canonical_json(activation.artifact)
        try:
            with self._sessions() as session, session.begin():
                if session.get(
                    DurablePromotionDecisionRow,
                    activation.promotion_decision_hash,
                ) is None:
                    raise PromotionPersistenceError(
                        "persisted_promotion_decision_required"
                    )
                row = session.get(
                    AutomationActivationRow,
                    activation.activation_hash,
                )
                if row is None:
                    session.add(
                        AutomationActivationRow(
                            activation_hash=activation.activation_hash,
                            artifact_hash=activation.artifact_hash,
                            artifact_json=artifact_json,
                            environment=activation.environment.name,
                            promotion_decision_hash=(
                                activation.promotion_decision_hash
                            ),
                            execution_attestation_id=(
                                activation.execution_attestation_id
                            ),
                            live_epoch=activation.live_epoch,
                            risk_policy_epoch=activation.risk_policy_epoch,
                            activated_at=ensure_utc(activation.activated_at),
                            rollback=activation.rollback,
                        )
                    )
                    session.flush()
                elif (
                    row.artifact_json != artifact_json
                    or row.promotion_decision_hash
                    != activation.promotion_decision_hash
                ):
                    raise PromotionPersistenceError(
                        "automation_activation_identity_conflict"
                    )
                _persist_transition(session, transition)
                _set_desired_activation(
                    session,
                    activation_hash=activation.activation_hash,
                    now=transition.requested_at,
                )
        except PromotionPersistenceError:
            raise
        except SQLAlchemyError:
            raise PromotionPersistenceError(
                "promotion_repository_unavailable"
            ) from None

    def request_inactive(self, transition: AutomationTransitionRequest) -> None:
        if (
            not isinstance(transition, AutomationTransitionRequest)
            or transition.environment is not Environment.TESTNET
        ):
            raise PromotionPersistenceError(
                "valid_automation_transition_required"
            )
        try:
            with self._sessions() as session, session.begin():
                _persist_transition(session, transition)
                _set_desired_activation(
                    session,
                    activation_hash=None,
                    now=transition.requested_at,
                )
        except PromotionPersistenceError:
            raise
        except SQLAlchemyError:
            raise PromotionPersistenceError(
                "promotion_repository_unavailable"
            ) from None

    def mark_transition_applied(
        self,
        transition: AutomationTransitionRequest,
        lifecycle: AutomationLifecycleEvent,
    ) -> None:
        if (
            lifecycle.action != transition.action
            or lifecycle.activation_hash != transition.activation_hash
            or lifecycle.environment is not transition.environment
            or lifecycle.reason != transition.reason
        ):
            raise PromotionPersistenceError(
                "automation_lifecycle_binding_mismatch"
            )
        lifecycle_ref = content_hash(
            (
                "AUTOMATION_LIFECYCLE_V1",
                transition.transition_ref,
                lifecycle.action,
                lifecycle.activation_hash,
                lifecycle.environment,
                lifecycle.recorded_at.isoformat(),
                lifecycle.reason,
            )
        )
        applied_at = ensure_utc(lifecycle.recorded_at)
        try:
            with self._sessions() as session, session.begin():
                row = session.get(
                    AutomationTransitionRow,
                    transition.transition_ref,
                )
                if row is None:
                    raise PromotionPersistenceError(
                        "automation_transition_required"
                    )
                existing = session.scalar(
                    select(AutomationLifecycleRow).where(
                        AutomationLifecycleRow.transition_ref
                        == transition.transition_ref
                    )
                )
                if existing is not None:
                    if existing.lifecycle_ref != lifecycle_ref:
                        raise PromotionPersistenceError(
                            "automation_lifecycle_identity_conflict"
                        )
                    return
                row.state = "APPLIED"
                row.applied_at = applied_at
                session.add(
                    AutomationLifecycleRow(
                        lifecycle_ref=lifecycle_ref,
                        transition_ref=transition.transition_ref,
                        action=lifecycle.action,
                        activation_hash=lifecycle.activation_hash,
                        environment=lifecycle.environment.name,
                        recorded_at=applied_at,
                        reason=lifecycle.reason,
                    )
                )
        except PromotionPersistenceError:
            raise
        except SQLAlchemyError:
            raise PromotionPersistenceError(
                "promotion_repository_unavailable"
            ) from None

    def current_desired_activation(self) -> ActivationRecord | None:
        try:
            with self._sessions() as session:
                desired = session.get(
                    AutomationDesiredStateRow,
                    Environment.TESTNET.name,
                )
                if desired is None or desired.activation_hash is None:
                    return None
                row = session.get(
                    AutomationActivationRow,
                    desired.activation_hash,
                )
                if row is None:
                    raise PromotionPersistenceError(
                        "automation_desired_activation_missing"
                    )
                return _activation_from_row(row)
        except PromotionPersistenceError:
            raise
        except SQLAlchemyError:
            raise PromotionPersistenceError(
                "promotion_repository_unavailable"
            ) from None

    def contains_decision(self, decision: GateDecision) -> bool:
        if not isinstance(decision, GateDecision) or not _decision_hash_matches(
            decision
        ):
            return False
        try:
            with self._sessions() as session:
                row = session.get(
                    DurablePromotionDecisionRow,
                    decision.decision_hash,
                )
                evidence = session.get(
                    PromotionEvidenceSnapshotRow,
                    decision.evidence_hash,
                )
                return bool(
                    row is not None
                    and evidence is not None
                    and row.canonical_json == _canonical_json(decision)
                    and _hash_json(evidence.canonical_json)
                    == evidence.evidence_hash
                )
        except SQLAlchemyError:
            return False

    def contains_activation_target(
        self,
        *,
        artifact_hash: str,
        promotion_decision_hash: str,
    ) -> bool:
        try:
            with self._sessions() as session:
                row = session.scalar(
                    select(AutomationActivationRow).where(
                        AutomationActivationRow.artifact_hash == artifact_hash,
                        AutomationActivationRow.promotion_decision_hash
                        == promotion_decision_hash,
                    )
                )
                return row is not None and _activation_row_is_valid(row)
        except SQLAlchemyError:
            return False

    def contains_decision_hash(self, decision_hash: str) -> bool:
        try:
            with self._sessions() as session:
                row = session.get(DurablePromotionDecisionRow, decision_hash)
                if row is None:
                    return False
                return _decision_hash_matches(_decision_from_json(row.canonical_json))
        except (SQLAlchemyError, PromotionPersistenceError, ValueError):
            return False

    def contains_activation_hash(self, activation_hash: str) -> bool:
        try:
            with self._sessions() as session:
                row = session.get(AutomationActivationRow, activation_hash)
                return row is not None and _activation_row_is_valid(row)
        except (SQLAlchemyError, PromotionPersistenceError, ValueError):
            return False


def _require_activation_binding(
    activation: ActivationRecord,
    transition: AutomationTransitionRequest,
) -> None:
    if (
        not isinstance(activation, ActivationRecord)
        or not isinstance(transition, AutomationTransitionRequest)
        or activation.environment is not Environment.TESTNET
        or transition.environment is not Environment.TESTNET
        or transition.activation_hash != activation.activation_hash
        or activation.artifact.artifact_hash != activation.artifact_hash
        or activation.artifact.hashes != activation.hashes
        or activation.artifact.execution_attestation_id
        != activation.execution_attestation_id
        or activation.artifact.live_epoch != activation.live_epoch
        or activation.artifact.risk_policy_epoch != activation.risk_policy_epoch
    ):
        raise PromotionPersistenceError("automation_activation_binding_mismatch")


def _persist_transition(
    session: Session,
    transition: AutomationTransitionRequest,
) -> None:
    requested_at = ensure_utc(transition.requested_at)
    row = session.get(AutomationTransitionRow, transition.transition_ref)
    if row is None:
        session.add(
            AutomationTransitionRow(
                transition_ref=transition.transition_ref,
                action=transition.action,
                activation_hash=transition.activation_hash,
                environment=transition.environment.name,
                state="REQUESTED",
                requested_at=requested_at,
                applied_at=None,
                reason=transition.reason,
            )
        )
        session.flush()
        return
    if (
        row.action != transition.action
        or row.activation_hash != transition.activation_hash
        or row.environment != transition.environment.name
        or row.reason != transition.reason
    ):
        raise PromotionPersistenceError("automation_transition_identity_conflict")


def _set_desired_activation(
    session: Session,
    *,
    activation_hash: str | None,
    now: datetime,
) -> None:
    updated_at = ensure_utc(now)
    row = session.get(
        AutomationDesiredStateRow,
        Environment.TESTNET.name,
    )
    if row is None:
        session.add(
            AutomationDesiredStateRow(
                environment=Environment.TESTNET.name,
                activation_hash=activation_hash,
                version=0,
                updated_at=updated_at,
            )
        )
        return
    row.activation_hash = activation_hash
    row.version += 1
    row.updated_at = updated_at


def _activation_from_row(row: AutomationActivationRow) -> ActivationRecord:
    artifact = _artifact_from_json(row.artifact_json)
    if artifact.artifact_hash != row.artifact_hash:
        raise PromotionPersistenceError("automation_artifact_hash_mismatch")
    return ActivationRecord(
        activation_hash=row.activation_hash,
        artifact_hash=row.artifact_hash,
        environment=Environment[row.environment],
        hashes=artifact.hashes,
        execution_attestation_id=row.execution_attestation_id,
        live_epoch=row.live_epoch,
        risk_policy_epoch=row.risk_policy_epoch,
        promotion_decision_hash=row.promotion_decision_hash,
        activated_at=_database_utc(row.activated_at),
        rollback=row.rollback,
        artifact=artifact,
    )


def _activation_row_is_valid(row: AutomationActivationRow) -> bool:
    activation = _activation_from_row(row)
    return (
        activation.activation_hash == row.activation_hash
        and activation.artifact.artifact_hash == row.artifact_hash
        and activation.execution_attestation_id
        == activation.artifact.execution_attestation_id
        and activation.live_epoch == activation.artifact.live_epoch
        and activation.risk_policy_epoch == activation.artifact.risk_policy_epoch
    )


def _artifact_from_json(payload: str) -> ImmutableStrategyArtifact:
    value = json.loads(payload)
    return ImmutableStrategyArtifact(
        hashes=EvidenceHashes(**value["hashes"]),
        environment=Environment(value["environment"]),
        execution_attestation_id=value["execution_attestation_id"],
        live_epoch=value["live_epoch"],
        risk_policy_epoch=value["risk_policy_epoch"],
        max_intent_exposure_usdt=Decimal(value["max_intent_exposure_usdt"]),
        max_planned_loss_usdt=Decimal(value["max_planned_loss_usdt"]),
    )


def _decision_from_json(payload: str) -> GateDecision:
    value = json.loads(payload)
    return GateDecision(
        eligible=value["eligible"],
        stage=PromotionStage(value["stage"]),
        decision_type=value["decision_type"],
        missing_evidence=tuple(value["missing_evidence"]),
        evidence_hash=value["evidence_hash"],
        retained_hashes=EvidenceHashes(**value["retained_hashes"]),
        execution_attestation_id=value["execution_attestation_id"],
        live_epoch=value["live_epoch"],
        risk_policy_epoch=value["risk_policy_epoch"],
        approval_event_hash=value["approval_event_hash"],
        bounded_exposure_usdt=(
            None
            if value["bounded_exposure_usdt"] is None
            else Decimal(value["bounded_exposure_usdt"])
        ),
        decision_hash=value["decision_hash"],
    )


def _decision_hash_matches(decision: GateDecision) -> bool:
    expected = content_hash(
        (
            decision.eligible,
            decision.stage,
            decision.decision_type,
            decision.missing_evidence,
            decision.evidence_hash,
            decision.retained_hashes,
            decision.execution_attestation_id,
            decision.live_epoch,
            decision.risk_policy_epoch,
            decision.approval_event_hash,
            decision.bounded_exposure_usdt,
        )
    )
    return expected == decision.decision_hash


def _canonical_json(value: object) -> str:
    return json.dumps(
        _canonical_data(value),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )


def _canonical_data(value: Any) -> Any:
    if isinstance(value, Decimal):
        return canonical_decimal_text(value)
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {
            item.name: _canonical_data(getattr(value, item.name))
            for item in fields(value)
        }
    if isinstance(value, (tuple, list)):
        return [_canonical_data(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_canonical_data(item) for item in value)
    return value


def _hash_json(payload: str) -> str:
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _database_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return ensure_utc(value)
