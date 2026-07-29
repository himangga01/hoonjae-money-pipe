"""Account-locked SQLAlchemy adapters for durable live authority boundaries."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.control.telegram.commands import (
    CommandError,
    ControlStepUpEvidence,
    ControlStepUpEvidenceVerifier,
    require_control_step_up_evidence,
)
from money_pipe.domain.values import canonical_decimal_text, ensure_utc
from money_pipe.execution.execution_control import ExecutionControlState
from money_pipe.persistence.models import (
    ControlStepUpConsumptionRow,
    DurablePromotionDecisionRow,
    ExecutionIncidentRow,
    LiveActivationCandidateRow,
    LiveActivationCurrentRow,
    LiveActivationStepUpConsumptionRow,
    PromotionEvidenceSnapshotRow,
)
from money_pipe.persistence.promotion import (
    SqlAlchemyPromotionRepository,
    _canonical_json,
    _decision_from_json,
    _decision_hash_matches,
    _hash_json,
)
from money_pipe.persistence.promotion_state import (
    PromotionStatePersistenceError,
    _control_row,
    _deserialize_state,
    _lock_account,
    _serialize_state,
    _state_row,
)
from money_pipe.promotion.evidence import EvidenceHashes, content_hash
from money_pipe.promotion.gates import GateDecision, PromotionStage
from money_pipe.promotion.live_activation import (
    ActivationKind,
    BoundedLiveCandidate,
    LiveActivationCommitPermit,
    LiveActivationCommitPermitVerifier,
    LiveActivationPersistenceReceipt,
    LiveActivationReceiptIssuer,
)
from money_pipe.promotion.live_lock import LiveLock
from money_pipe.promotion.state import PromotionLiveState, relock_promotion_state
from money_pipe.promotion.step_up import (
    PromotionStepUpTarget,
    StepUpAuthorization,
    StepUpError,
    StepUpOperation,
    require_step_up_authorization,
)

_CONTROL_OPERATIONS = frozenset(
    {"RESUME", "EMERGENCY_FLATTEN", "LIVE_UNLOCK"}
)
_AUTHORIZATION_MAX_AGE = timedelta(seconds=30)
_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


class LiveAuthorityPersistenceError(RuntimeError):
    """A durable live-authority row is absent, conflicting, or unavailable."""


class SqlAlchemyDurableLiveActivationRepository:
    """Atomically consume one step-up and advance one LIVE candidate projection."""

    durable = True

    __slots__ = (
        "_commit_permit_verifier",
        "_environment",
        "_hashed_account",
        "_live_lock",
        "_promotion_repository",
        "_receipt_issuer",
        "_sessions",
    )

    def __init__(
        self,
        sessions: Callable[[], Session],
        *,
        environment: str,
        hashed_account: str,
        live_lock: LiveLock,
        receipt_issuer: LiveActivationReceiptIssuer,
        commit_permit_verifier: LiveActivationCommitPermitVerifier,
    ) -> None:
        _require_account_dependencies(
            sessions,
            environment=environment,
            hashed_account=hashed_account,
        )
        if environment != "LIVE":
            raise LiveAuthorityPersistenceError("live_environment_required")
        if not isinstance(live_lock, LiveLock):
            raise TypeError("live_lock_required")
        if not isinstance(receipt_issuer, LiveActivationReceiptIssuer):
            raise TypeError("live_activation_receipt_issuer_required")
        if not isinstance(
            commit_permit_verifier,
            LiveActivationCommitPermitVerifier,
        ):
            raise TypeError(
                "live_activation_commit_permit_verifier_required"
            )
        self._sessions = sessions
        self._environment = environment
        self._hashed_account = hashed_account
        self._live_lock = live_lock
        self._receipt_issuer = receipt_issuer
        self._commit_permit_verifier = commit_permit_verifier
        self._promotion_repository = SqlAlchemyPromotionRepository(sessions)

    def contains_decision(self, decision: GateDecision) -> bool:
        return self._promotion_repository.contains_decision(decision)

    def current_candidate(
        self,
    ) -> tuple[BoundedLiveCandidate, LiveActivationPersistenceReceipt] | None:
        try:
            with self._sessions() as session:
                state_row = _state_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                control = _control_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                projection = session.scalar(
                    select(LiveActivationCurrentRow).where(
                        LiveActivationCurrentRow.environment
                        == self._environment,
                        LiveActivationCurrentRow.hashed_account
                        == self._hashed_account,
                    )
                )
                if (
                    state_row is None
                    or control is None
                    or projection is None
                ):
                    return None
                _checked_deserialize_state(state_row)
                row = session.get(
                    LiveActivationCandidateRow,
                    projection.activation_hash,
                )
                if row is None:
                    raise LiveAuthorityPersistenceError(
                        "current_live_candidate_missing"
                    )
                if (
                    row.environment != self._environment
                    or row.hashed_account != self._hashed_account
                    or projection.environment != self._environment
                    or projection.hashed_account != self._hashed_account
                ):
                    raise LiveAuthorityPersistenceError(
                        "current_live_candidate_account_mismatch"
                    )
                candidate = _candidate_from_row(row)
                if not _candidate_is_current(
                    candidate,
                    state_row=state_row,
                    control=control,
                ):
                    return None
                consumption = session.get(
                    LiveActivationStepUpConsumptionRow,
                    row.authorization_challenge_hash,
                )
                if (
                    consumption is None
                    or consumption.activation_hash != candidate.activation_hash
                    or consumption.environment != self._environment
                    or consumption.hashed_account != self._hashed_account
                ):
                    raise LiveAuthorityPersistenceError(
                        "live_activation_consumption_missing"
                    )
                _require_exact_persisted_decision(session, candidate)
                receipt = self._receipt_issuer.issue(
                    candidate_hash=candidate.activation_hash,
                    authorization_challenge_hash=(
                        row.authorization_challenge_hash
                    ),
                    prior_candidate_hash=candidate.prior_candidate_hash,
                )
                return candidate, receipt
        except LiveAuthorityPersistenceError:
            raise
        except (SQLAlchemyError, TypeError, ValueError):
            raise LiveAuthorityPersistenceError(
                "live_activation_repository_unavailable"
            ) from None

    def commit_candidate_once(
        self,
        candidate: BoundedLiveCandidate,
        *,
        authorization: StepUpAuthorization,
        commit_permit: LiveActivationCommitPermit,
        authorization_challenge_hash: str,
    ) -> LiveActivationPersistenceReceipt | None:
        _require_candidate(candidate)
        try:
            self._commit_permit_verifier.verify(
                commit_permit,
                candidate=candidate,
            )
        except (PermissionError, TypeError, ValueError):
            raise LiveAuthorityPersistenceError(
                "trusted_live_activation_commit_permit_required"
            ) from None
        try:
            authorization = require_step_up_authorization(
                authorization,
                live_lock=self._live_lock,
            )
        except StepUpError:
            raise LiveAuthorityPersistenceError(
                "durable_step_up_authorization_required"
            ) from None
        if (
            authorization_challenge_hash != authorization.challenge_hash
            or not is_canonical_sha256_reference(
                authorization_challenge_hash
            )
        ):
            raise LiveAuthorityPersistenceError(
                "live_activation_authorization_challenge_mismatch"
            )
        if (
            candidate.step_up_authorization_hash
            != _authorization_hash(authorization)
        ):
            raise LiveAuthorityPersistenceError(
                "live_activation_authorization_hash_mismatch"
            )
        try:
            with self._sessions() as session, session.begin():
                _lock_account(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                state_row = _state_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                control = _control_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                if state_row is None or control is None:
                    raise LiveAuthorityPersistenceError(
                        "live_activation_account_state_required"
                    )
                state = _checked_deserialize_state(state_row)
                created_at = ensure_utc(candidate.created_at)
                _require_effective_time(
                    created_at,
                    state_row=state_row,
                    control=control,
                    reason="live_activation_time_regression",
                )
                if not _state_and_control_match(state_row, control):
                    raise LiveAuthorityPersistenceError(
                        "live_activation_authority_mismatch"
                    )
                projection = session.scalar(
                    select(LiveActivationCurrentRow)
                    .where(
                        LiveActivationCurrentRow.environment
                        == self._environment,
                        LiveActivationCurrentRow.hashed_account
                        == self._hashed_account,
                    )
                    .with_for_update()
                )
                current = _current_candidate_for_transition(
                    session,
                    projection=projection,
                    state_row=state_row,
                    control=control,
                )
                current_hash = (
                    None if current is None else current.activation_hash
                )
                if candidate.prior_candidate_hash != current_hash:
                    return None
                _require_candidate_account_authority(
                    candidate,
                    state_row=state_row,
                    control=control,
                )
                _require_exact_persisted_decision(session, candidate)
                _require_durable_step_up(
                    state,
                    candidate=candidate,
                    current=current,
                    authorization=authorization,
                )
                challenge_hash = authorization.challenge_hash
                if (
                    session.get(
                        LiveActivationStepUpConsumptionRow,
                        challenge_hash,
                    )
                    is not None
                    or session.scalar(
                        select(LiveActivationCandidateRow).where(
                            LiveActivationCandidateRow.authorization_challenge_hash
                            == challenge_hash
                        )
                    )
                    is not None
                ):
                    return None
                if session.get(
                    LiveActivationCandidateRow,
                    candidate.activation_hash,
                ) is not None:
                    return None

                session.add(
                    LiveActivationCandidateRow(
                        activation_hash=candidate.activation_hash,
                        environment=self._environment,
                        hashed_account=self._hashed_account,
                        candidate_json=_candidate_json(candidate),
                        kind=candidate.kind.value,
                        promotion_decision_hash=(
                            candidate.promotion_decision_hash
                        ),
                        authorization_challenge_hash=challenge_hash,
                        prior_candidate_hash=candidate.prior_candidate_hash,
                        live_epoch=candidate.live_epoch,
                        risk_policy_epoch=candidate.risk_policy_epoch,
                        created_at=created_at,
                    )
                )
                session.flush()
                session.add(
                    LiveActivationStepUpConsumptionRow(
                        authorization_challenge_hash=challenge_hash,
                        activation_hash=candidate.activation_hash,
                        environment=self._environment,
                        hashed_account=self._hashed_account,
                        consumed_at=created_at,
                    )
                )
                if projection is None:
                    projection = LiveActivationCurrentRow(
                        live_activation_current_id=str(
                            uuid5(
                                NAMESPACE_URL,
                                "money-pipe:live-activation-current:"
                                f"{self._environment}:{self._hashed_account}",
                            )
                        ),
                        environment=self._environment,
                        hashed_account=self._hashed_account,
                        activation_hash=candidate.activation_hash,
                        version=0,
                        updated_at=created_at,
                    )
                    session.add(projection)
                else:
                    projection.activation_hash = candidate.activation_hash
                    projection.version += 1
                    projection.updated_at = created_at

                state.live_state = PromotionLiveState.CANDIDATE
                state.reason_code = "bounded_live_activation_candidate"
                _write_state_row(state_row, state, now=created_at)
                control.live_state = "LOCKED"
                control.reason = "bounded_live_activation_candidate"
                control.version += 1
                control.updated_at = created_at
                session.flush()

                return self._receipt_issuer.issue(
                    candidate_hash=candidate.activation_hash,
                    authorization_challenge_hash=challenge_hash,
                    prior_candidate_hash=candidate.prior_candidate_hash,
                )
        except LiveAuthorityPersistenceError:
            raise
        except IntegrityError as error:
            if _is_unique_conflict(error):
                return None
            raise LiveAuthorityPersistenceError(
                "live_activation_repository_unavailable"
            ) from None
        except (SQLAlchemyError, TypeError, ValueError):
            raise LiveAuthorityPersistenceError(
                "live_activation_repository_unavailable"
            ) from None


class SqlAlchemyDurableControlStepUpConsumer:
    """Consume control challenge and callback hashes under the account lock."""

    durable = True

    __slots__ = (
        "_clock",
        "_environment",
        "_hashed_account",
        "_sessions",
        "_verifier",
    )

    def __init__(
        self,
        sessions: Callable[[], Session],
        *,
        environment: str,
        hashed_account: str,
        clock: Callable[[], datetime],
        verifier: ControlStepUpEvidenceVerifier,
    ) -> None:
        _require_account_dependencies(
            sessions,
            environment=environment,
            hashed_account=hashed_account,
        )
        if not callable(clock):
            raise TypeError("control_step_up_clock_required")
        if not isinstance(verifier, ControlStepUpEvidenceVerifier):
            raise TypeError("control_step_up_verifier_required")
        self._sessions = sessions
        self._environment = environment
        self._hashed_account = hashed_account
        self._clock = clock
        self._verifier = verifier

    async def consume_once(
        self,
        evidence: ControlStepUpEvidence,
        *,
        callback_ref: str,
        operation: str,
    ) -> bool:
        try:
            evidence = self._verifier.verify(evidence)
        except CommandError:
            raise LiveAuthorityPersistenceError(
                "trusted_control_step_up_required"
            ) from None
        if operation not in _CONTROL_OPERATIONS:
            raise LiveAuthorityPersistenceError(
                "control_step_up_operation_required"
            )
        callback_hash = control_callback_ref_hash(callback_ref)
        context_hash = control_step_up_context_hash(evidence, operation)
        now = ensure_utc(self._clock())
        try:
            with self._sessions() as session, session.begin():
                _lock_account(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                state_row = _state_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                control = _control_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                if state_row is None or control is None:
                    raise LiveAuthorityPersistenceError(
                        "control_step_up_account_state_required"
                    )
                if not _state_and_control_match(state_row, control):
                    raise LiveAuthorityPersistenceError(
                        "control_step_up_authority_mismatch"
                    )
                if (
                    session.get(
                        ControlStepUpConsumptionRow,
                        evidence.challenge_ref,
                    )
                    is not None
                    or session.scalar(
                        select(ControlStepUpConsumptionRow).where(
                            ControlStepUpConsumptionRow.callback_ref_hash
                            == callback_hash
                        )
                    )
                    is not None
                ):
                    return False
                state = _checked_deserialize_state(state_row)
                if evidence.challenge_ref in state.consumed_challenges:
                    return False
                _require_effective_time(
                    now,
                    state_row=state_row,
                    control=control,
                    reason="control_step_up_time_regression",
                )
                verified_at = ensure_utc(evidence.verified_at)
                if (
                    verified_at > now
                    or control.incident_epoch != evidence.incident_epoch
                ):
                    raise LiveAuthorityPersistenceError(
                        "control_step_up_binding_mismatch"
                    )
                state.consumed_challenges.add(evidence.challenge_ref)
                session.add(
                    ControlStepUpConsumptionRow(
                        challenge_ref=evidence.challenge_ref,
                        callback_ref_hash=callback_hash,
                        promotion_security_state_id=(
                            state_row.promotion_security_state_id
                        ),
                        execution_control_id=control.execution_control_id,
                        operation=operation,
                        incident_epoch=evidence.incident_epoch,
                        audit_head=evidence.audit_head,
                        event_watermark=evidence.event_watermark,
                        context_hash=context_hash,
                        verified_at=verified_at,
                        consumed_at=now,
                    )
                )
                _write_state_row(state_row, state, now=now)
                session.flush()
                return True
        except LiveAuthorityPersistenceError:
            raise
        except IntegrityError as error:
            if _is_unique_conflict(error):
                return False
            raise LiveAuthorityPersistenceError(
                "control_step_up_store_unavailable"
            ) from None
        except (SQLAlchemyError, TypeError, ValueError):
            raise LiveAuthorityPersistenceError(
                "control_step_up_store_unavailable"
            ) from None


class SqlAlchemyNewExposurePausePort:
    """Persist a conservative pause and relock both promotion and send fences."""

    durable = True

    __slots__ = ("_environment", "_hashed_account", "_sessions")

    def __init__(
        self,
        sessions: Callable[[], Session],
        *,
        environment: str,
        hashed_account: str,
    ) -> None:
        _require_account_dependencies(
            sessions,
            environment=environment,
            hashed_account=hashed_account,
        )
        self._sessions = sessions
        self._environment = environment
        self._hashed_account = hashed_account

    def pause_new_exposure(
        self,
        *,
        reason: str,
        occurred_at: datetime,
        locked_until: datetime,
    ) -> None:
        if not isinstance(reason, str) or _REASON.fullmatch(reason) is None:
            raise LiveAuthorityPersistenceError(
                "canonical_exposure_pause_reason_required"
            )
        occurred = ensure_utc(occurred_at)
        until = ensure_utc(locked_until)
        if until <= occurred:
            raise LiveAuthorityPersistenceError(
                "positive_exposure_pause_window_required"
            )
        try:
            with self._sessions() as session, session.begin():
                _lock_account(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                state_row = _state_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                control = _control_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                if state_row is None or control is None:
                    raise LiveAuthorityPersistenceError(
                        "exposure_pause_account_state_required"
                    )
                state = _checked_deserialize_state(state_row)
                state_latched = (
                    state.live_state is PromotionLiveState.LATCHED
                )
                control_latched = (
                    control.state
                    == ExecutionControlState.LATCHED_CRITICAL.value
                )
                if state_latched and control_latched:
                    return
                if state_latched or control_latched:
                    raise LiveAuthorityPersistenceError(
                        "exposure_pause_latched_projection_mismatch"
                    )
                if not _state_and_control_match(state_row, control):
                    raise LiveAuthorityPersistenceError(
                        "exposure_pause_authority_mismatch"
                    )
                _require_effective_time(
                    occurred,
                    state_row=state_row,
                    control=control,
                    reason="exposure_pause_time_regression",
                )
                if (
                    state.locked_until is None
                    or ensure_utc(state.locked_until) != until
                ):
                    raise LiveAuthorityPersistenceError(
                        "exposure_pause_window_mismatch"
                    )
                if (
                    state.reason_code == reason
                    and state.live_state is PromotionLiveState.LOCKED
                    and control.state
                    == ExecutionControlState.PAUSE_NEW_EXPOSURE.value
                    and control.live_state == "LOCKED"
                    and _state_and_control_match(state_row, control)
                ):
                    return
                relock_promotion_state(state, reason)
                _write_state_row(state_row, state, now=occurred)
                control.state = (
                    ExecutionControlState.PAUSE_NEW_EXPOSURE.value
                )
                control.live_state = "LOCKED"
                control.live_epoch = state.live_epoch
                control.risk_policy_epoch = state.risk_policy_epoch
                control.incident_epoch += 1
                control.reason = reason
                control.version += 1
                control.updated_at = occurred

                correlation_ref = content_hash(
                    (
                        "STEP_UP_EXPOSURE_PAUSE_V1",
                        self._environment,
                        self._hashed_account,
                        state.live_epoch,
                        control.incident_epoch,
                        reason,
                        occurred.isoformat(),
                        until.isoformat(),
                    )
                )
                incident_id = str(
                    uuid5(
                        NAMESPACE_URL,
                        f"money-pipe:execution-incident:{correlation_ref}",
                    )
                )
                if session.get(ExecutionIncidentRow, incident_id) is None:
                    session.add(
                        ExecutionIncidentRow(
                            incident_id=incident_id,
                            execution_control_id=(
                                control.execution_control_id
                            ),
                            correlation_ref=correlation_ref,
                            reason=reason,
                            state="OPEN",
                            opened_at=occurred,
                            resolved_at=None,
                        )
                    )
                session.flush()
        except LiveAuthorityPersistenceError:
            raise
        except (SQLAlchemyError, TypeError, ValueError):
            raise LiveAuthorityPersistenceError(
                "exposure_pause_store_unavailable"
            ) from None


def control_step_up_context_hash(
    evidence: ControlStepUpEvidence,
    operation: str,
) -> str:
    """Hash the durable operation, incident, audit head, and event watermark."""
    evidence = require_control_step_up_evidence(evidence)
    if operation not in _CONTROL_OPERATIONS:
        raise LiveAuthorityPersistenceError(
            "control_step_up_operation_required"
        )
    return content_hash(
        (
            "CONTROL_STEP_UP_CONTEXT_V1",
            operation,
            evidence.incident_epoch,
            evidence.audit_head,
            evidence.event_watermark,
        )
    )


def control_callback_ref_hash(callback_ref: str) -> str:
    """Persist only a domain-separated hash of the opaque callback reference."""
    if not isinstance(callback_ref, str) or not callback_ref:
        raise LiveAuthorityPersistenceError("callback_ref_required")
    material = f"CONTROL_CALLBACK_REF_V1\0{callback_ref}".encode("utf-8")
    return "sha256:" + hashlib.sha256(material).hexdigest()


def _require_account_dependencies(
    sessions: object,
    *,
    environment: str,
    hashed_account: str,
) -> None:
    if not callable(sessions):
        raise TypeError("session_factory_required")
    if environment not in {"TESTNET", "LIVE"}:
        raise LiveAuthorityPersistenceError("execution_environment_required")
    if not is_canonical_sha256_reference(hashed_account):
        raise LiveAuthorityPersistenceError(
            "canonical_hashed_account_required"
        )


def _require_candidate(candidate: object) -> None:
    if type(candidate) is not BoundedLiveCandidate:
        raise LiveAuthorityPersistenceError(
            "bounded_live_candidate_required"
        )
    if (
        type(candidate.kind) is not ActivationKind
        or type(candidate.retained_hashes) is not EvidenceHashes
    ):
        raise LiveAuthorityPersistenceError(
            "bounded_live_candidate_types_required"
        )
    if candidate.live_authority_granted is not False:
        raise LiveAuthorityPersistenceError(
            "live_authority_candidate_forbidden"
        )
    if (
        not isinstance(candidate.bounded_exposure_usdt, Decimal)
        or not candidate.bounded_exposure_usdt.is_finite()
        or candidate.bounded_exposure_usdt <= 0
    ):
        raise LiveAuthorityPersistenceError(
            "positive_finite_bounded_exposure_required"
        )
    if any(
        isinstance(epoch, bool)
        or not isinstance(epoch, int)
        or epoch < 0
        for epoch in (candidate.live_epoch, candidate.risk_policy_epoch)
    ):
        raise LiveAuthorityPersistenceError(
            "nonnegative_live_candidate_epochs_required"
        )
    values = (
        candidate.activation_hash,
        candidate.promotion_decision_hash,
        candidate.promotion_evidence_hash,
        candidate.execution_attestation_id,
        candidate.approval_event_hash,
        candidate.worm_confirmation_ref,
        candidate.restore_evidence_hash,
        candidate.protection_attestation_hash,
        candidate.step_up_authorization_hash,
    )
    if any(not is_canonical_sha256_reference(value) for value in values):
        raise LiveAuthorityPersistenceError(
            "canonical_live_candidate_required"
        )
    if (
        candidate.prior_candidate_hash is not None
        and not is_canonical_sha256_reference(
            candidate.prior_candidate_hash
        )
    ):
        raise LiveAuthorityPersistenceError(
            "canonical_live_candidate_required"
        )
    ensure_utc(candidate.created_at)
    if _candidate_activation_hash(candidate) != candidate.activation_hash:
        raise LiveAuthorityPersistenceError(
            "live_candidate_hash_mismatch"
        )


def _candidate_activation_hash(candidate: BoundedLiveCandidate) -> str:
    return content_hash(
        (
            candidate.kind,
            candidate.promotion_decision_hash,
            candidate.promotion_evidence_hash,
            candidate.retained_hashes,
            candidate.execution_attestation_id,
            candidate.live_epoch,
            candidate.risk_policy_epoch,
            candidate.approval_event_hash,
            candidate.worm_confirmation_ref,
            candidate.restore_evidence_hash,
            candidate.protection_attestation_hash,
            candidate.bounded_exposure_usdt,
            candidate.step_up_authorization_hash,
            candidate.prior_candidate_hash,
            candidate.created_at.isoformat(),
        )
    )


def _authorization_hash(authorization: StepUpAuthorization) -> str:
    return content_hash(
        (
            authorization.challenge_hash,
            authorization.operation,
            authorization.target_hash,
            authorization.verified_at.isoformat(),
        )
    )


def _require_candidate_account_authority(
    candidate: BoundedLiveCandidate,
    *,
    state_row,
    control,
) -> None:
    if (
        candidate.execution_attestation_id
        != state_row.execution_attestation_id
        or candidate.execution_attestation_id
        != control.execution_attestation_id
        or candidate.live_epoch != state_row.live_epoch
        or candidate.live_epoch != control.live_epoch
        or candidate.risk_policy_epoch != state_row.risk_policy_epoch
        or candidate.risk_policy_epoch != control.risk_policy_epoch
        or state_row.live_state
        not in {
            PromotionLiveState.LOCKED.value,
            PromotionLiveState.CANDIDATE.value,
        }
        or control.live_state != "LOCKED"
        or control.state != ExecutionControlState.RUNNING.value
    ):
        raise LiveAuthorityPersistenceError(
            "live_candidate_authority_mismatch"
        )


def _require_exact_persisted_decision(
    session: Session,
    candidate: BoundedLiveCandidate,
) -> GateDecision:
    row = session.get(
        DurablePromotionDecisionRow,
        candidate.promotion_decision_hash,
    )
    if row is None:
        raise LiveAuthorityPersistenceError(
            "persisted_promotion_decision_required"
        )
    evidence = session.get(PromotionEvidenceSnapshotRow, row.evidence_hash)
    try:
        decision = _decision_from_json(row.canonical_json)
    except (
        DecimalException,
        KeyError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
    ):
        raise LiveAuthorityPersistenceError(
            "persisted_promotion_decision_invalid"
        ) from None
    expected_type = (
        "AUTOMATED_STRATEGY"
        if candidate.kind is ActivationKind.AUTOMATED
        else "MANUAL_LIVE_ENGINE"
    )
    if (
        evidence is None
        or evidence.evidence_type
        != (
            "AUTOMATED"
            if candidate.kind is ActivationKind.AUTOMATED
            else "MANUAL"
        )
        or _hash_json(evidence.canonical_json) != evidence.evidence_hash
        or evidence.evidence_hash != row.evidence_hash
        or evidence.dataset_hash
        != candidate.retained_hashes.dataset_hash
        or evidence.strategy_hash
        != candidate.retained_hashes.strategy_hash
        or evidence.risk_policy_hash
        != candidate.retained_hashes.risk_policy_hash
        or evidence.scorecard_hash
        != candidate.retained_hashes.scorecard_hash
        or not _decision_hash_matches(decision)
        or row.canonical_json != _canonical_json(decision)
        or decision.decision_hash != row.decision_hash
        or decision.decision_hash != candidate.promotion_decision_hash
        or decision.evidence_hash != row.evidence_hash
        or decision.evidence_hash != candidate.promotion_evidence_hash
        or row.stage != decision.stage.value
        or row.eligible is not decision.eligible
        or row.execution_attestation_id
        != decision.execution_attestation_id
        or row.live_epoch != decision.live_epoch
        or row.risk_policy_epoch != decision.risk_policy_epoch
        or decision.retained_hashes != candidate.retained_hashes
        or decision.eligible is not True
        or decision.stage is not PromotionStage.BOUNDED_LIVE_CANDIDATE
        or decision.decision_type != expected_type
        or decision.execution_attestation_id
        != candidate.execution_attestation_id
        or decision.live_epoch != candidate.live_epoch
        or decision.risk_policy_epoch != candidate.risk_policy_epoch
        or decision.approval_event_hash != candidate.approval_event_hash
        or (
            candidate.kind is ActivationKind.AUTOMATED
            and decision.bounded_exposure_usdt
            != candidate.bounded_exposure_usdt
        )
        or (
            candidate.kind is ActivationKind.MANUAL
            and decision.bounded_exposure_usdt is not None
        )
    ):
        raise LiveAuthorityPersistenceError(
            "persisted_promotion_decision_invalid"
        )
    return decision


def _require_durable_step_up(
    state,
    *,
    candidate: BoundedLiveCandidate,
    current: BoundedLiveCandidate | None,
    authorization: StepUpAuthorization,
) -> None:
    operation = (
        StepUpOperation.LIVE_UNLOCK
        if current is None
        else StepUpOperation.RISK_LIMIT_INCREASE
    )
    current_exposure = (
        Decimal("0")
        if current is None
        else current.bounded_exposure_usdt
    )
    target = PromotionStepUpTarget(
        operation=operation,
        execution_attestation_id=candidate.execution_attestation_id,
        promotion_decision_hash=candidate.promotion_decision_hash,
        approval_event_hash=candidate.approval_event_hash,
        risk_policy_hash=candidate.retained_hashes.risk_policy_hash,
        live_epoch=candidate.live_epoch,
        risk_policy_epoch=candidate.risk_policy_epoch,
        current_exposure_usdt=current_exposure,
        requested_exposure_usdt=candidate.bounded_exposure_usdt,
    )
    stored = state.issued_challenges.get(authorization.challenge_hash)
    verified_at = ensure_utc(authorization.verified_at)
    candidate_created_at = ensure_utc(candidate.created_at)
    if (
        authorization.operation is not operation
        or authorization.target_hash != target.target_hash
        or stored is None
        or authorization.challenge_hash
        not in state.consumed_challenges
        or stored.challenge_hash != authorization.challenge_hash
        or stored.operation != operation.value
        or stored.target_hash != target.target_hash
        or verified_at < stored.issued_at
        or verified_at >= stored.expires_at
        or candidate_created_at < verified_at
        or candidate_created_at >= stored.expires_at
        or candidate_created_at - verified_at >= _AUTHORIZATION_MAX_AGE
    ):
        raise LiveAuthorityPersistenceError(
            "durable_step_up_authorization_required"
        )


def _candidate_is_current(candidate, *, state_row, control) -> bool:
    return bool(
        candidate.execution_attestation_id
        == state_row.execution_attestation_id
        == control.execution_attestation_id
        and candidate.live_epoch
        == state_row.live_epoch
        == control.live_epoch
        and candidate.risk_policy_epoch
        == state_row.risk_policy_epoch
        == control.risk_policy_epoch
        and state_row.live_state == PromotionLiveState.CANDIDATE.value
        and control.live_state == "LOCKED"
        and control.state == ExecutionControlState.RUNNING.value
    )


def _current_candidate_for_transition(
    session: Session,
    *,
    projection,
    state_row,
    control,
) -> BoundedLiveCandidate | None:
    if projection is None:
        return None
    row = session.get(
        LiveActivationCandidateRow,
        projection.activation_hash,
    )
    if row is None:
        raise LiveAuthorityPersistenceError(
            "current_live_candidate_missing"
        )
    candidate = _candidate_from_row(row)
    if (
        row.environment != projection.environment
        or row.hashed_account != projection.hashed_account
    ):
        raise LiveAuthorityPersistenceError(
            "current_live_candidate_account_mismatch"
        )
    return (
        candidate
        if _candidate_is_current(
            candidate,
            state_row=state_row,
            control=control,
        )
        else None
    )


def _state_and_control_match(state_row, control) -> bool:
    return bool(
        state_row.execution_attestation_id
        == control.execution_attestation_id
        and state_row.live_epoch == control.live_epoch
        and state_row.risk_policy_epoch == control.risk_policy_epoch
    )


def _checked_deserialize_state(state_row):
    try:
        state = _deserialize_state(state_row.state_json)
    except PromotionStatePersistenceError:
        raise LiveAuthorityPersistenceError(
            "invalid_promotion_security_state"
        ) from None
    if (
        state_row.state_json != _serialize_state(state)
        or state.execution_attestation_id
        != state_row.execution_attestation_id
        or state.live_epoch != state_row.live_epoch
        or state.risk_policy_epoch != state_row.risk_policy_epoch
        or state.live_state.value != state_row.live_state
    ):
        raise LiveAuthorityPersistenceError(
            "promotion_security_state_projection_mismatch"
        )
    return state


def _candidate_json(candidate: BoundedLiveCandidate) -> str:
    payload = {
        "activation_hash": candidate.activation_hash,
        "approval_event_hash": candidate.approval_event_hash,
        "bounded_exposure_usdt": canonical_decimal_text(
            candidate.bounded_exposure_usdt
        ),
        "created_at": ensure_utc(candidate.created_at).isoformat(),
        "execution_attestation_id": candidate.execution_attestation_id,
        "kind": candidate.kind.value,
        "live_authority_granted": candidate.live_authority_granted,
        "live_epoch": candidate.live_epoch,
        "prior_candidate_hash": candidate.prior_candidate_hash,
        "promotion_decision_hash": candidate.promotion_decision_hash,
        "promotion_evidence_hash": candidate.promotion_evidence_hash,
        "protection_attestation_hash": (
            candidate.protection_attestation_hash
        ),
        "restore_evidence_hash": candidate.restore_evidence_hash,
        "retained_hashes": {
            "backtest_hash": candidate.retained_hashes.backtest_hash,
            "dataset_hash": candidate.retained_hashes.dataset_hash,
            "promotion_policy_hash": (
                candidate.retained_hashes.promotion_policy_hash
            ),
            "registry_hash": candidate.retained_hashes.registry_hash,
            "risk_policy_hash": candidate.retained_hashes.risk_policy_hash,
            "score_formula_hash": (
                candidate.retained_hashes.score_formula_hash
            ),
            "scorecard_hash": candidate.retained_hashes.scorecard_hash,
            "strategy_hash": candidate.retained_hashes.strategy_hash,
        },
        "risk_policy_epoch": candidate.risk_policy_epoch,
        "step_up_authorization_hash": (
            candidate.step_up_authorization_hash
        ),
        "worm_confirmation_ref": candidate.worm_confirmation_ref,
    }
    return json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )


def _candidate_from_row(
    row: LiveActivationCandidateRow,
) -> BoundedLiveCandidate:
    try:
        value = json.loads(row.candidate_json)
        candidate = BoundedLiveCandidate(
            activation_hash=value["activation_hash"],
            kind=ActivationKind(value["kind"]),
            promotion_decision_hash=value["promotion_decision_hash"],
            promotion_evidence_hash=value["promotion_evidence_hash"],
            retained_hashes=EvidenceHashes(**value["retained_hashes"]),
            execution_attestation_id=value["execution_attestation_id"],
            live_epoch=value["live_epoch"],
            risk_policy_epoch=value["risk_policy_epoch"],
            approval_event_hash=value["approval_event_hash"],
            worm_confirmation_ref=value["worm_confirmation_ref"],
            restore_evidence_hash=value["restore_evidence_hash"],
            protection_attestation_hash=value[
                "protection_attestation_hash"
            ],
            bounded_exposure_usdt=Decimal(
                value["bounded_exposure_usdt"]
            ),
            step_up_authorization_hash=value[
                "step_up_authorization_hash"
            ],
            prior_candidate_hash=value["prior_candidate_hash"],
            created_at=ensure_utc(
                datetime.fromisoformat(value["created_at"])
            ),
            live_authority_granted=value["live_authority_granted"],
        )
        _require_candidate(candidate)
    except (
        DecimalException,
        KeyError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
    ):
        raise LiveAuthorityPersistenceError(
            "invalid_live_candidate_payload"
        ) from None
    if (
        row.activation_hash != candidate.activation_hash
        or row.kind != candidate.kind.value
        or row.promotion_decision_hash
        != candidate.promotion_decision_hash
        or row.prior_candidate_hash != candidate.prior_candidate_hash
        or row.live_epoch != candidate.live_epoch
        or row.risk_policy_epoch != candidate.risk_policy_epoch
        or _database_utc(row.created_at) != candidate.created_at
        or row.candidate_json != _candidate_json(candidate)
    ):
        raise LiveAuthorityPersistenceError(
            "live_candidate_row_mismatch"
        )
    return candidate


def _write_state_row(state_row, state, *, now: datetime) -> None:
    state.validate()
    if state.execution_attestation_id is None:
        raise LiveAuthorityPersistenceError(
            "execution_attestation_required"
        )
    state_row.state_json = _serialize_state(state)
    state_row.live_state = state.live_state.value
    state_row.execution_attestation_id = state.execution_attestation_id
    state_row.live_epoch = state.live_epoch
    state_row.risk_policy_epoch = state.risk_policy_epoch
    state_row.version += 1
    state_row.updated_at = ensure_utc(now)


def _require_effective_time(
    value: datetime,
    *,
    state_row,
    control,
    reason: str,
) -> None:
    timestamp = ensure_utc(value)
    if timestamp < max(
        _database_utc(state_row.updated_at),
        _database_utc(control.updated_at),
    ):
        raise LiveAuthorityPersistenceError(reason)


def _is_unique_conflict(error: IntegrityError) -> bool:
    constraint = getattr(
        getattr(error.orig, "diag", None),
        "constraint_name",
        None,
    )
    if constraint in {
        "pk_control_step_up_consumption",
        "pk_live_activation_step_up_consumption",
        "uq_control_step_up_consumption_callback",
        "uq_live_activation_candidate_step_up",
        "uq_live_activation_step_up_candidate",
    }:
        return True
    return "UNIQUE constraint failed" in str(error.orig)


def _database_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return ensure_utc(value)


__all__ = [
    "LiveAuthorityPersistenceError",
    "SqlAlchemyDurableControlStepUpConsumer",
    "SqlAlchemyDurableLiveActivationRepository",
    "SqlAlchemyNewExposurePausePort",
    "control_callback_ref_hash",
    "control_step_up_context_hash",
]
