"""SQLite contracts for durable live, control step-up, and exposure-pause adapters."""

import json
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from money_pipe.control.telegram.commands import (
    CommandError,
    DurableControlStepUpAuthority,
    create_control_step_up_evidence_pair,
)
from money_pipe.execution.execution_control import ExecutionControlState
from money_pipe.persistence.live_authority import (
    LiveAuthorityPersistenceError,
    SqlAlchemyDurableControlStepUpConsumer,
    SqlAlchemyDurableLiveActivationRepository,
    SqlAlchemyNewExposurePausePort,
    control_callback_ref_hash,
)
from money_pipe.persistence.models import (
    ControlStepUpConsumptionRow,
    DurablePromotionDecisionRow,
    ExecutionControlRow,
    ExecutionIncidentRow,
    LiveActivationCandidateRow,
    LiveActivationCurrentRow,
    LiveActivationStepUpConsumptionRow,
    PromotionEvidenceSnapshotRow,
    PromotionSecurityStateRow,
)
from money_pipe.persistence.promotion import SqlAlchemyPromotionRepository
from money_pipe.persistence.promotion_state import SqlAlchemyPromotionStateStore
from money_pipe.promotion.evidence import (
    ApprovalEvidence,
    EvidenceHashes,
    ManualPromotionEvidence,
    SafetyIncidentCounts,
    TestnetEvidence as PromotionTestnetEvidence,
    content_hash,
)
from money_pipe.promotion.gates import GateDecision, ManualPromotionGate
from money_pipe.promotion.live_activation import (
    ActivationKind,
    BoundedLiveCandidate,
    create_live_activation_commit_permit_pair,
    create_live_activation_receipt_pair,
)
from money_pipe.promotion.live_lock import LiveLock, LiveState
from money_pipe.promotion.service import PersistedPromotionDecision
from money_pipe.promotion.state import (
    PromotionLiveState,
)
from money_pipe.promotion.step_up import (
    PromotionStepUpTarget,
    StepUpAuthorization,
    StepUpLockedError,
    StepUpOperation,
    StepUpService,
    TotpVerification,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 29, 13, 0, tzinfo=UTC)
ACCOUNT = "sha256:" + "1" * 64
ATTESTATION = "sha256:" + "2" * 64


def _hash(marker: str) -> str:
    return "sha256:" + marker * 64


def _hashes() -> EvidenceHashes:
    return EvidenceHashes(
        dataset_hash=_hash("3"),
        strategy_hash=_hash("4"),
        risk_policy_hash=_hash("5"),
        backtest_hash=_hash("6"),
        score_formula_hash=_hash("7"),
        scorecard_hash=_hash("8"),
        promotion_policy_hash=_hash("9"),
        registry_hash=_hash("a"),
    )


def _manual_evidence(*, live_epoch: int = 3) -> ManualPromotionEvidence:
    return ManualPromotionEvidence(
        hashes=_hashes(),
        testnet=PromotionTestnetEvidence(
            calendar_days=30,
            completed_count=30,
            net_return=Decimal("0.02"),
            safety=SafetyIncidentCounts(),
            execution_attestation_id=ATTESTATION,
            live_epoch=live_epoch,
            risk_policy_epoch=4,
            audit_hash=_hash("c"),
            scenarios=ManualPromotionGate.REQUIRED_SCENARIOS,
        ),
        approval=ApprovalEvidence(_hash("b")),
    )


@dataclass(slots=True)
class _AcceptingProvider:
    marker: str

    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        del one_time_code, at
        return TotpVerification(True, _hash(self.marker))


class _NoopPause:
    def pause_new_exposure(
        self,
        *,
        reason: str,
        occurred_at: datetime,
        locked_until: datetime,
    ) -> None:
        del reason, occurred_at, locked_until


class _FailingPause:
    def pause_new_exposure(
        self,
        *,
        reason: str,
        occurred_at: datetime,
        locked_until: datetime,
    ) -> None:
        del reason, occurred_at, locked_until
        raise RuntimeError("synthetic_pause_crash")


@dataclass(slots=True)
class _Database:
    engine: Engine
    sessions: sessionmaker[Session]
    state_store: SqlAlchemyPromotionStateStore
    decision: GateDecision


@pytest.fixture
def database() -> Iterator[_Database]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    tables = (
        ExecutionControlRow.__table__,
        ExecutionIncidentRow.__table__,
        PromotionSecurityStateRow.__table__,
        PromotionEvidenceSnapshotRow.__table__,
        DurablePromotionDecisionRow.__table__,
        LiveActivationCandidateRow.__table__,
        LiveActivationCurrentRow.__table__,
        LiveActivationStepUpConsumptionRow.__table__,
        ControlStepUpConsumptionRow.__table__,
    )
    for table in tables:
        table.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as session:
        session.add(
            ExecutionControlRow(
                execution_control_id="00000000-0000-0000-0000-000000000001",
                environment="LIVE",
                hashed_account=ACCOUNT,
                execution_attestation_id=ATTESTATION,
                live_state="LOCKED",
                live_epoch=3,
                risk_policy_epoch=4,
                state=ExecutionControlState.RUNNING.value,
                incident_epoch=7,
                reason="normal",
                version=0,
                updated_at=NOW,
            )
        )
    state_store = SqlAlchemyPromotionStateStore.initialize_locked(
        sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        execution_attestation_id=ATTESTATION,
        live_epoch=3,
        risk_policy_epoch=4,
        clock=lambda: NOW,
    )
    evidence = _manual_evidence()
    decision = ManualPromotionGate().evaluate(evidence)
    SqlAlchemyPromotionRepository(sessions).append_decision(
        PersistedPromotionDecision(
            decision,
            NOW,
            authoritative_evidence=evidence,
        )
    )
    try:
        yield _Database(engine, sessions, state_store, decision)
    finally:
        engine.dispose()


def _candidate(
    decision: GateDecision,
    *,
    authorization: StepUpAuthorization,
    prior_candidate_hash: str | None = None,
    exposure: Decimal = Decimal("100"),
    created_at: datetime = NOW + timedelta(seconds=2),
    authorization_hash: str | None = None,
    worm_confirmation_ref: str = _hash("d"),
    restore_evidence_hash: str = _hash("e"),
    protection_attestation_hash: str = _hash("f"),
) -> BoundedLiveCandidate:
    if authorization_hash is None:
        authorization_hash = content_hash(
            (
                authorization.challenge_hash,
                authorization.operation,
                authorization.target_hash,
                authorization.verified_at.isoformat(),
            )
        )
    assert decision.execution_attestation_id is not None
    assert decision.live_epoch is not None
    assert decision.risk_policy_epoch is not None
    assert decision.approval_event_hash is not None
    material = (
        ActivationKind.MANUAL,
        decision.decision_hash,
        decision.evidence_hash,
        decision.retained_hashes,
        decision.execution_attestation_id,
        decision.live_epoch,
        decision.risk_policy_epoch,
        decision.approval_event_hash,
        worm_confirmation_ref,
        restore_evidence_hash,
        protection_attestation_hash,
        exposure,
        authorization_hash,
        prior_candidate_hash,
        created_at.isoformat(),
    )
    return BoundedLiveCandidate(
        activation_hash=content_hash(material),
        kind=ActivationKind.MANUAL,
        promotion_decision_hash=decision.decision_hash,
        promotion_evidence_hash=decision.evidence_hash,
        retained_hashes=decision.retained_hashes,
        execution_attestation_id=decision.execution_attestation_id,
        live_epoch=decision.live_epoch,
        risk_policy_epoch=decision.risk_policy_epoch,
        approval_event_hash=decision.approval_event_hash,
        worm_confirmation_ref=worm_confirmation_ref,
        restore_evidence_hash=restore_evidence_hash,
        protection_attestation_hash=protection_attestation_hash,
        bounded_exposure_usdt=exposure,
        step_up_authorization_hash=authorization_hash,
        prior_candidate_hash=prior_candidate_hash,
        created_at=created_at,
    )


def _step_up_authorization(
    database: _Database,
    *,
    decision: GateDecision | None = None,
    operation: StepUpOperation = StepUpOperation.LIVE_UNLOCK,
    current_exposure: Decimal = Decimal("0"),
    requested_exposure: Decimal = Decimal("100"),
    marker: str = "0",
    issued_at: datetime = NOW,
) -> tuple[LiveLock, StepUpAuthorization]:
    selected_decision = decision or database.decision
    assert selected_decision.execution_attestation_id is not None
    assert selected_decision.approval_event_hash is not None
    assert selected_decision.live_epoch is not None
    assert selected_decision.risk_policy_epoch is not None
    state_store = SqlAlchemyPromotionStateStore(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        clock=lambda: issued_at + timedelta(seconds=1),
    )
    live_lock = LiveLock.from_state_store(state_store)
    target = PromotionStepUpTarget(
        operation=operation,
        execution_attestation_id=ATTESTATION,
        promotion_decision_hash=selected_decision.decision_hash,
        approval_event_hash=selected_decision.approval_event_hash,
        risk_policy_hash=selected_decision.retained_hashes.risk_policy_hash,
        live_epoch=selected_decision.live_epoch,
        risk_policy_epoch=selected_decision.risk_policy_epoch,
        current_exposure_usdt=current_exposure,
        requested_exposure_usdt=requested_exposure,
    )
    service = StepUpService(
        _AcceptingProvider(marker),
        live_lock,
        exposure_pause=_NoopPause(),
    )
    challenge = service.issue_bound_challenge(target, now=issued_at)
    authorization = service.verify_bound_and_consume(
        challenge,
        target=target,
        one_time_code="accepted",
        now=issued_at + timedelta(seconds=1),
    )
    return live_lock, authorization


def test_live_candidate_and_step_up_consumption_commit_atomically_and_restart(
    database: _Database,
) -> None:
    live_lock, authorization = _step_up_authorization(database)
    first_pair = create_live_activation_receipt_pair()
    commit_permits = create_live_activation_commit_permit_pair()
    first = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=live_lock,
        receipt_issuer=first_pair.issuer,
        commit_permit_verifier=commit_permits.verifier,
    )
    candidate = _candidate(database.decision, authorization=authorization)
    commit_permit = commit_permits.issuer.issue(candidate=candidate)

    receipt = first.commit_candidate_once(
        candidate,
        authorization=authorization,
        authorization_challenge_hash=authorization.challenge_hash,
        commit_permit=commit_permit,
    )

    assert receipt is not None
    first_pair.verifier.verify(
        receipt,
        candidate=candidate,
        authorization_challenge_hash=authorization.challenge_hash,
    )
    assert first.contains_decision(database.decision)

    restarted_store = SqlAlchemyPromotionStateStore(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        clock=lambda: NOW + timedelta(seconds=3),
    )
    restarted_lock = LiveLock.from_state_store(restarted_store)
    assert restarted_lock.state is LiveState.CANDIDATE
    assert restarted_lock.live_epoch == candidate.live_epoch
    assert restarted_lock.risk_policy_epoch == candidate.risk_policy_epoch
    with database.sessions() as session:
        control_after_commit = session.scalar(select(ExecutionControlRow))
    assert control_after_commit is not None
    assert control_after_commit.live_state == "LOCKED"
    assert control_after_commit.live_epoch == candidate.live_epoch
    assert control_after_commit.risk_policy_epoch == candidate.risk_policy_epoch

    restarted_pair = create_live_activation_receipt_pair()
    restarted = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=live_lock,
        receipt_issuer=restarted_pair.issuer,
        commit_permit_verifier=commit_permits.verifier,
    )
    stored = restarted.current_candidate()
    assert stored is not None
    stored_candidate, restarted_receipt = stored
    assert stored_candidate == candidate
    restarted_pair.verifier.verify(
        restarted_receipt,
        candidate=candidate,
        authorization_challenge_hash=authorization.challenge_hash,
    )
    with pytest.raises(
        PermissionError,
        match="trusted_live_activation_receipt_required",
    ):
        first_pair.verifier.verify(
            restarted_receipt,
            candidate=candidate,
            authorization_challenge_hash=authorization.challenge_hash,
        )

    assert (
        restarted.commit_candidate_once(
            candidate,
            authorization=authorization,
            authorization_challenge_hash=authorization.challenge_hash,
            commit_permit=commit_permit,
        )
        is None
    )
    with database.sessions() as session:
        candidate_count = session.scalar(
            select(func.count()).select_from(LiveActivationCandidateRow)
        )
        consumption_count = session.scalar(
            select(func.count()).select_from(
                LiveActivationStepUpConsumptionRow
            )
        )
    assert candidate_count == 1
    assert consumption_count == 1


@pytest.mark.parametrize("missing_proof", ("issued", "consumed"))
def test_live_candidate_rejects_unissued_or_unconsumed_step_up(
    database: _Database,
    missing_proof: str,
) -> None:
    live_lock, authorization = _step_up_authorization(database)
    mutation_store = SqlAlchemyPromotionStateStore(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        clock=lambda: NOW + timedelta(seconds=1),
    )
    with mutation_store.transaction() as state:
        if missing_proof == "issued":
            del state.issued_challenges[authorization.challenge_hash]
        else:
            state.consumed_challenges.remove(
                authorization.challenge_hash
            )
    permit_pair = create_live_activation_commit_permit_pair()
    candidate = _candidate(database.decision, authorization=authorization)
    repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=live_lock,
        receipt_issuer=create_live_activation_receipt_pair().issuer,
        commit_permit_verifier=permit_pair.verifier,
    )

    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="durable_step_up_authorization_required",
    ):
        repository.commit_candidate_once(
            candidate,
            authorization=authorization,
            authorization_challenge_hash=authorization.challenge_hash,
            commit_permit=permit_pair.issuer.issue(candidate=candidate),
        )

    with database.sessions() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(
                    LiveActivationCandidateRow
                )
            )
            == 0
        )


def test_live_candidate_rejects_authorization_tuple_hash_mismatch(
    database: _Database,
) -> None:
    live_lock, authorization = _step_up_authorization(database)
    candidate = _candidate(
        database.decision,
        authorization=authorization,
        authorization_hash=_hash("c"),
    )
    permit_pair = create_live_activation_commit_permit_pair()
    repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=live_lock,
        receipt_issuer=create_live_activation_receipt_pair().issuer,
        commit_permit_verifier=permit_pair.verifier,
    )

    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="live_activation_authorization_hash_mismatch",
    ):
        repository.commit_candidate_once(
            candidate,
            authorization=authorization,
            authorization_challenge_hash=authorization.challenge_hash,
            commit_permit=permit_pair.issuer.issue(candidate=candidate),
        )


def test_live_candidate_rejects_nonfinite_exposure_and_time_regression(
    database: _Database,
) -> None:
    live_lock, authorization = _step_up_authorization(database)
    valid_candidate = _candidate(
        database.decision,
        authorization=authorization,
    )
    permit_pair = create_live_activation_commit_permit_pair()
    repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=live_lock,
        receipt_issuer=create_live_activation_receipt_pair().issuer,
        commit_permit_verifier=permit_pair.verifier,
    )

    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="positive_finite_bounded_exposure_required",
    ):
        repository.commit_candidate_once(
            replace(
                valid_candidate,
                bounded_exposure_usdt=Decimal("NaN"),
            ),
            authorization=authorization,
            authorization_challenge_hash=authorization.challenge_hash,
            commit_permit=permit_pair.issuer.issue(
                candidate=valid_candidate
            ),
        )

    regressed_candidate = _candidate(
        database.decision,
        authorization=authorization,
        created_at=NOW,
    )
    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="live_activation_time_regression",
    ):
        repository.commit_candidate_once(
            regressed_candidate,
            authorization=authorization,
            authorization_challenge_hash=authorization.challenge_hash,
            commit_permit=permit_pair.issuer.issue(
                candidate=regressed_candidate
            ),
        )


def test_live_candidate_rejects_stale_prior_with_fresh_step_up(
    database: _Database,
) -> None:
    first_lock, first_authorization = _step_up_authorization(database)
    permit_pair = create_live_activation_commit_permit_pair()
    receipts = create_live_activation_receipt_pair()
    first_candidate = _candidate(
        database.decision,
        authorization=first_authorization,
    )
    first_repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=first_lock,
        receipt_issuer=receipts.issuer,
        commit_permit_verifier=permit_pair.verifier,
    )
    assert (
        first_repository.commit_candidate_once(
            first_candidate,
            authorization=first_authorization,
            authorization_challenge_hash=(
                first_authorization.challenge_hash
            ),
            commit_permit=permit_pair.issuer.issue(
                candidate=first_candidate
            ),
        )
        is not None
    )

    second_lock, second_authorization = _step_up_authorization(
        database,
        operation=StepUpOperation.RISK_LIMIT_INCREASE,
        current_exposure=Decimal("100"),
        requested_exposure=Decimal("120"),
        marker="a",
        issued_at=NOW + timedelta(seconds=3),
    )
    stale_candidate = _candidate(
        database.decision,
        authorization=second_authorization,
        exposure=Decimal("120"),
        created_at=NOW + timedelta(seconds=5),
        prior_candidate_hash=None,
    )
    second_repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=second_lock,
        receipt_issuer=receipts.issuer,
        commit_permit_verifier=permit_pair.verifier,
    )

    assert (
        second_repository.commit_candidate_once(
            stale_candidate,
            authorization=second_authorization,
            authorization_challenge_hash=(
                second_authorization.challenge_hash
            ),
            commit_permit=permit_pair.issuer.issue(
                candidate=stale_candidate
            ),
        )
        is None
    )
    with database.sessions() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(
                    LiveActivationCandidateRow
                )
            )
            == 1
        )


def test_relocked_epoch_can_replace_stale_projection_with_live_unlock(
    database: _Database,
) -> None:
    first_lock, first_authorization = _step_up_authorization(database)
    permit_pair = create_live_activation_commit_permit_pair()
    receipts = create_live_activation_receipt_pair()
    first_candidate = _candidate(
        database.decision,
        authorization=first_authorization,
    )
    first_repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=first_lock,
        receipt_issuer=receipts.issuer,
        commit_permit_verifier=permit_pair.verifier,
    )
    assert (
        first_repository.commit_candidate_once(
            first_candidate,
            authorization=first_authorization,
            authorization_challenge_hash=(
                first_authorization.challenge_hash
            ),
            commit_permit=permit_pair.issuer.issue(
                candidate=first_candidate
            ),
        )
        is not None
    )
    assert first_lock.relock("candidate_demoted") == 4

    fresh_evidence = _manual_evidence(live_epoch=4)
    fresh_decision = ManualPromotionGate().evaluate(fresh_evidence)
    SqlAlchemyPromotionRepository(database.sessions).append_decision(
        PersistedPromotionDecision(
            fresh_decision,
            NOW + timedelta(seconds=3),
            authoritative_evidence=fresh_evidence,
        )
    )
    second_lock, second_authorization = _step_up_authorization(
        database,
        decision=fresh_decision,
        marker="a",
        issued_at=NOW + timedelta(seconds=3),
    )
    second_candidate = _candidate(
        fresh_decision,
        authorization=second_authorization,
        created_at=NOW + timedelta(seconds=5),
        prior_candidate_hash=None,
    )
    second_repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=second_lock,
        receipt_issuer=receipts.issuer,
        commit_permit_verifier=permit_pair.verifier,
    )

    assert (
        second_repository.commit_candidate_once(
            second_candidate,
            authorization=second_authorization,
            authorization_challenge_hash=(
                second_authorization.challenge_hash
            ),
            commit_permit=permit_pair.issuer.issue(
                candidate=second_candidate
            ),
        )
        is not None
    )
    with database.sessions() as session:
        projection = session.scalar(select(LiveActivationCurrentRow))
        candidate_count = session.scalar(
            select(func.count()).select_from(LiveActivationCandidateRow)
        )
    assert projection is not None
    assert projection.activation_hash == second_candidate.activation_hash
    assert candidate_count == 2


def test_live_candidate_rejects_commit_permit_for_different_evidence(
    database: _Database,
) -> None:
    live_lock, authorization = _step_up_authorization(database)
    permit_pair = create_live_activation_commit_permit_pair()
    valid_candidate = _candidate(
        database.decision,
        authorization=authorization,
    )
    forged_candidate = _candidate(
        database.decision,
        authorization=authorization,
        worm_confirmation_ref=_hash("0"),
    )
    repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=live_lock,
        receipt_issuer=create_live_activation_receipt_pair().issuer,
        commit_permit_verifier=permit_pair.verifier,
    )

    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="trusted_live_activation_commit_permit_required",
    ):
        repository.commit_candidate_once(
            forged_candidate,
            authorization=authorization,
            authorization_challenge_hash=authorization.challenge_hash,
            commit_permit=permit_pair.issuer.issue(
                candidate=valid_candidate
            ),
        )


def test_corrupt_live_candidate_payload_fails_closed_after_restart(
    database: _Database,
) -> None:
    live_lock, authorization = _step_up_authorization(database)
    permit_pair = create_live_activation_commit_permit_pair()
    candidate = _candidate(database.decision, authorization=authorization)
    repository = SqlAlchemyDurableLiveActivationRepository(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        live_lock=live_lock,
        receipt_issuer=create_live_activation_receipt_pair().issuer,
        commit_permit_verifier=permit_pair.verifier,
    )
    assert (
        repository.commit_candidate_once(
            candidate,
            authorization=authorization,
            authorization_challenge_hash=authorization.challenge_hash,
            commit_permit=permit_pair.issuer.issue(candidate=candidate),
        )
        is not None
    )
    with database.sessions.begin() as session:
        row = session.get(
            LiveActivationCandidateRow,
            candidate.activation_hash,
        )
        assert row is not None
        row.candidate_json = "{}"

    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="invalid_live_candidate_payload",
    ):
        repository.current_candidate()


async def test_control_step_up_consumes_challenge_and_callback_once_across_restart(
    database: _Database,
) -> None:
    pair = create_control_step_up_evidence_pair()
    challenge_ref = _hash("2")
    evidence = pair.issuer.issue(
        challenge_ref=challenge_ref,
        incident_epoch=7,
        audit_head=_hash("3"),
        event_watermark=_hash("4"),
        verified_at=NOW + timedelta(seconds=1),
    )
    operation = "RESUME"
    with database.sessions() as session:
        before_control = session.scalar(select(ExecutionControlRow))
        assert before_control is not None
        before_control_version = before_control.version
    first_consumer = SqlAlchemyDurableControlStepUpConsumer(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        clock=lambda: NOW + timedelta(seconds=2),
        verifier=pair.verifier,
    )
    first = DurableControlStepUpAuthority(
        verifier=pair.verifier,
        consumer=first_consumer,
    )

    consumed = await first.verify_and_consume(
        evidence,
        challenge_ref=challenge_ref,
        incident_epoch=7,
        audit_head=_hash("3"),
        event_watermark=_hash("4"),
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=30),
        now=NOW + timedelta(seconds=2),
        callback_ref="callback-control-1",
        operation=operation,
    )

    assert consumed == evidence
    restarted = DurableControlStepUpAuthority(
        verifier=pair.verifier,
        consumer=SqlAlchemyDurableControlStepUpConsumer(
            database.sessions,
            environment="LIVE",
            hashed_account=ACCOUNT,
            clock=lambda: NOW + timedelta(seconds=3),
            verifier=pair.verifier,
        ),
    )
    with pytest.raises(CommandError, match="control_step_up_replayed"):
        await restarted.verify_and_consume(
            evidence,
            challenge_ref=challenge_ref,
            incident_epoch=7,
            audit_head=_hash("3"),
            event_watermark=_hash("4"),
            issued_at=NOW,
            expires_at=NOW + timedelta(seconds=30),
            now=NOW + timedelta(seconds=3),
            callback_ref="callback-control-2",
            operation=operation,
        )

    second_ref = _hash("6")
    second_evidence = pair.issuer.issue(
        challenge_ref=second_ref,
        incident_epoch=7,
        audit_head=_hash("7"),
        event_watermark=_hash("8"),
        verified_at=NOW + timedelta(seconds=3),
    )
    duplicate_callback_consumer = SqlAlchemyDurableControlStepUpConsumer(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        clock=lambda: NOW + timedelta(seconds=4),
        verifier=pair.verifier,
    )
    assert (
        await duplicate_callback_consumer.consume_once(
            second_evidence,
            callback_ref="callback-control-1",
            operation=operation,
        )
        is False
    )

    with database.sessions() as session:
        rows = tuple(session.scalars(select(ControlStepUpConsumptionRow)))
        control = session.scalar(select(ExecutionControlRow))
    assert len(rows) == 1
    assert rows[0].challenge_ref == challenge_ref
    assert rows[0].callback_ref_hash == control_callback_ref_hash(
        "callback-control-1"
    )
    assert "callback_ref" not in rows[0].__table__.columns
    assert "callback-control-1" not in {
        value
        for value in vars(rows[0]).values()
        if isinstance(value, str)
    }
    assert control is not None
    assert control.version == before_control_version
    with database.state_store.transaction() as state:
        assert challenge_ref in state.consumed_challenges


async def test_control_consumer_rejects_foreign_evidence_issuer(
    database: _Database,
) -> None:
    trusted_pair = create_control_step_up_evidence_pair()
    foreign_pair = create_control_step_up_evidence_pair()
    foreign_evidence = foreign_pair.issuer.issue(
        challenge_ref=_hash("2"),
        incident_epoch=7,
        audit_head=_hash("3"),
        event_watermark=_hash("4"),
        verified_at=NOW + timedelta(seconds=1),
    )
    consumer = SqlAlchemyDurableControlStepUpConsumer(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        clock=lambda: NOW + timedelta(seconds=2),
        verifier=trusted_pair.verifier,
    )

    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="trusted_control_step_up_required",
    ):
        await consumer.consume_once(
            foreign_evidence,
            callback_ref="callback-control-foreign",
            operation="RESUME",
        )

    with database.sessions() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(
                    ControlStepUpConsumptionRow
                )
            )
            == 0
        )


async def test_control_consumer_rejects_state_json_projection_drift(
    database: _Database,
) -> None:
    pair = create_control_step_up_evidence_pair()
    evidence = pair.issuer.issue(
        challenge_ref=_hash("2"),
        incident_epoch=7,
        audit_head=_hash("3"),
        event_watermark=_hash("4"),
        verified_at=NOW + timedelta(seconds=1),
    )
    with database.sessions.begin() as session:
        row = session.scalar(select(PromotionSecurityStateRow))
        assert row is not None
        payload = json.loads(row.state_json)
        payload["live_epoch"] = 2
        row.state_json = json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
    consumer = SqlAlchemyDurableControlStepUpConsumer(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        clock=lambda: NOW + timedelta(seconds=2),
        verifier=pair.verifier,
    )

    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="promotion_security_state_projection_mismatch",
    ):
        await consumer.consume_once(
            evidence,
            callback_ref="callback-control-drift",
            operation="RESUME",
        )


def test_exposure_pause_relocks_promotion_and_control_in_one_account_uow(
    database: _Database,
) -> None:
    live_lock = LiveLock.from_state_store(database.state_store)
    live_lock.mark_candidate("bounded_live_candidate")
    locked_until = NOW + timedelta(minutes=16)
    with database.state_store.transaction() as state:
        state.locked_until = locked_until
    with database.sessions() as session:
        before = session.scalar(select(ExecutionControlRow))
        assert before is not None
        before_version = before.version
        before_incident_epoch = before.incident_epoch
    pause = SqlAlchemyNewExposurePausePort(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
    )

    pause.pause_new_exposure(
        reason="step_up_locked",
        occurred_at=NOW + timedelta(minutes=1),
        locked_until=locked_until,
    )

    restarted_store = SqlAlchemyPromotionStateStore(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        clock=lambda: NOW + timedelta(minutes=1),
    )
    restarted = LiveLock.from_state_store(restarted_store)
    with database.sessions() as session:
        control = session.scalar(select(ExecutionControlRow))
        incidents = tuple(session.scalars(select(ExecutionIncidentRow)))
        state = session.scalar(select(PromotionSecurityStateRow))
    assert restarted.state is LiveState.LOCKED
    assert restarted.live_epoch == 4
    with restarted_store.transaction() as durable_state:
        assert durable_state.locked_until == locked_until
    assert state is not None and state.live_epoch == 4
    assert control is not None
    assert control.state == ExecutionControlState.PAUSE_NEW_EXPOSURE.value
    assert control.live_state == "LOCKED"
    assert control.live_epoch == 4
    assert control.version == before_version + 1
    assert control.incident_epoch == before_incident_epoch + 1
    assert len(incidents) == 1
    assert incidents[0].reason == "step_up_locked"


def test_exposure_pause_never_weakens_latched_critical_state(
    database: _Database,
) -> None:
    with database.state_store.transaction() as state:
        state.live_state = PromotionLiveState.LATCHED
        state.reason_code = "critical_incident"
    with database.sessions() as session:
        before_state = session.scalar(select(PromotionSecurityStateRow))
        before_control = session.scalar(select(ExecutionControlRow))
        assert before_state is not None
        assert before_control is not None
        before = (
            before_state.state_json,
            before_state.live_state,
            before_state.live_epoch,
            before_state.version,
            before_control.state,
            before_control.live_state,
            before_control.live_epoch,
            before_control.incident_epoch,
            before_control.version,
        )

    SqlAlchemyNewExposurePausePort(
        database.sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
    ).pause_new_exposure(
        reason="step_up_locked",
        occurred_at=NOW + timedelta(minutes=1),
        locked_until=NOW + timedelta(minutes=16),
    )

    with database.sessions() as session:
        after_state = session.scalar(select(PromotionSecurityStateRow))
        after_control = session.scalar(select(ExecutionControlRow))
        incident_count = session.scalar(
            select(func.count()).select_from(ExecutionIncidentRow)
        )
        assert after_state is not None
        assert after_control is not None
        after = (
            after_state.state_json,
            after_state.live_state,
            after_state.live_epoch,
            after_state.version,
            after_control.state,
            after_control.live_state,
            after_control.live_epoch,
            after_control.incident_epoch,
            after_control.version,
        )
    assert after == before
    assert incident_count == 0


def test_exposure_pause_rejects_one_sided_latched_projection(
    database: _Database,
) -> None:
    with database.state_store.transaction() as state:
        state.live_state = PromotionLiveState.LATCHED
        state.reason_code = "critical_incident"
    with database.sessions.begin() as session:
        control = session.scalar(select(ExecutionControlRow))
        assert control is not None
        control.state = ExecutionControlState.RUNNING.value

    with pytest.raises(
        LiveAuthorityPersistenceError,
        match="exposure_pause_latched_projection_mismatch",
    ):
        SqlAlchemyNewExposurePausePort(
            database.sessions,
            environment="LIVE",
            hashed_account=ACCOUNT,
        ).pause_new_exposure(
            reason="step_up_locked",
            occurred_at=NOW + timedelta(minutes=1),
            locked_until=NOW + timedelta(minutes=16),
        )


@dataclass(slots=True)
class _RejectingProvider:
    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        del one_time_code, at
        return TotpVerification(False, None)


def test_fifth_step_up_failure_atomically_pauses_send_fence_before_callback(
    database: _Database,
) -> None:
    lock = LiveLock.from_state_store(database.state_store)
    service = StepUpService(
        _RejectingProvider(),
        lock,
        exposure_pause=_FailingPause(),
    )

    for second in range(4):
        at = NOW + timedelta(seconds=second)
        challenge = service.issue_challenge(
            operation=StepUpOperation.LIVE_UNLOCK,
            target_hash=_hash("f"),
            now=at,
        )
        with pytest.raises(PermissionError, match="verification_failed"):
            service.verify_and_consume(
                challenge,
                operation=StepUpOperation.LIVE_UNLOCK,
                one_time_code="rejected",
                now=at,
            )

    at = NOW + timedelta(seconds=4)
    challenge = service.issue_challenge(
        operation=StepUpOperation.LIVE_UNLOCK,
        target_hash=_hash("f"),
        now=at,
    )
    with pytest.raises(StepUpLockedError):
        service.verify_and_consume(
            challenge,
            operation=StepUpOperation.LIVE_UNLOCK,
            one_time_code="rejected",
            now=at,
        )

    with database.sessions() as session:
        control = session.scalar(select(ExecutionControlRow))
        incidents = tuple(session.scalars(select(ExecutionIncidentRow)))
        state = session.scalar(select(PromotionSecurityStateRow))
    assert state is not None
    assert state.live_state == PromotionLiveState.LOCKED.value
    assert control is not None
    assert control.state == ExecutionControlState.PAUSE_NEW_EXPOSURE.value
    assert control.live_state == "LOCKED"
    assert incidents and incidents[-1].reason == "step_up_locked"


def test_followup_pause_failure_keeps_atomic_step_up_pause_committed() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    ExecutionControlRow.__table__.create(engine)
    ExecutionIncidentRow.__table__.create(engine)
    PromotionSecurityStateRow.__table__.create(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as session:
        session.add(
            ExecutionControlRow(
                execution_control_id="00000000-0000-0000-0000-000000000002",
                environment="LIVE",
                hashed_account=ACCOUNT,
                execution_attestation_id=ATTESTATION,
                live_state="LOCKED",
                live_epoch=3,
                risk_policy_epoch=4,
                state=ExecutionControlState.RUNNING.value,
                incident_epoch=0,
                reason="normal",
                version=0,
                updated_at=NOW,
            )
        )
    store = SqlAlchemyPromotionStateStore.initialize_locked(
        sessions,
        environment="LIVE",
        hashed_account=ACCOUNT,
        execution_attestation_id=ATTESTATION,
        live_epoch=3,
        risk_policy_epoch=4,
        clock=lambda: NOW,
    )
    lock = LiveLock.from_state_store(store)
    service = StepUpService(
        _RejectingProvider(),
        lock,
        exposure_pause=_FailingPause(),
    )
    try:
        for second in range(4):
            at = NOW + timedelta(seconds=second)
            challenge = service.issue_challenge(
                operation=StepUpOperation.LIVE_UNLOCK,
                target_hash=_hash("f"),
                now=at,
            )
            with pytest.raises(PermissionError, match="verification_failed"):
                service.verify_and_consume(
                    challenge,
                    operation=StepUpOperation.LIVE_UNLOCK,
                    one_time_code="rejected",
                    now=at,
                )
        at = NOW + timedelta(seconds=4)
        challenge = service.issue_challenge(
            operation=StepUpOperation.LIVE_UNLOCK,
            target_hash=_hash("f"),
            now=at,
        )
        with pytest.raises(
            StepUpLockedError,
            match="new_exposure_pause_failed",
        ):
            service.verify_and_consume(
                challenge,
                operation=StepUpOperation.LIVE_UNLOCK,
                one_time_code="rejected",
                now=at,
            )
        assert lock.state is LiveState.LOCKED
        assert lock.live_epoch == 4
        with sessions() as session:
            control = session.scalar(select(ExecutionControlRow))
            incidents = tuple(session.scalars(select(ExecutionIncidentRow)))
        assert control is not None
        assert control.state == ExecutionControlState.PAUSE_NEW_EXPOSURE.value
        assert len(incidents) == 1
        assert incidents[0].reason == "step_up_locked"
    finally:
        engine.dispose()
