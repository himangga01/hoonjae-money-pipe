"""전체 증거가 결속된 경우에만 bounded-live 후보를 만드는 여정을 검증한다."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import MarketType
from money_pipe.exchange.gate.capabilities import (
    ProtectionBinding,
    StopPriceSource,
    create_atomic_protection_authority_pair,
    verify_atomic_protection,
)
from money_pipe.audit.anchor import (
    AnchorAction,
    AnchorCoordinator,
    InMemoryWormPort,
)
from money_pipe.audit.chain import AuditChain, TombstoneCatalog
from money_pipe.promotion.evidence import (
    ApprovalEvidence,
    AutomatedPromotionEvidence,
    EvidenceHashes,
    HoldoutEvidence,
    ManualPromotionEvidence,
    RegistryEvidence,
    SafetyIncidentCounts,
    TestnetEvidence as PromotionTestnetEvidence,
    content_hash,
)
from money_pipe.promotion.gates import (
    AutomatedPromotionGate,
    ManualPromotionGate,
    PromotionStage,
)
from money_pipe.promotion.live_activation import (
    ActivationKind,
    BoundedLiveCandidate,
    BoundedLiveActivationRequest,
    LiveActivationCommitPermit,
    LiveActivationCommitPermitVerifier,
    LiveActivationPersistenceReceipt,
    LiveActivationReceiptIssuer,
    LiveActivationService,
    LiveActivationStatus,
    create_live_activation_commit_permit_pair,
    create_live_activation_receipt_pair,
)
from money_pipe.promotion.live_lock import (
    LiveAuthorityError,
    LiveLock,
    LiveState,
    SubmissionAuthorityEvidence,
)
from money_pipe.promotion.protection_evidence import (
    ProtectionEvidenceDecision,
    ProtectionEvidenceGate,
    ProtectionEvidenceRequest,
)
from money_pipe.promotion.service import (
    InMemoryPromotionRepository,
    PersistedPromotionDecision,
)
from money_pipe.promotion.step_up import (
    PromotionStepUpTarget,
    StepUpAuthorization,
    StepUpOperation,
    StepUpService,
    TotpVerification,
)
from money_pipe.security.recovery import (
    create_restore_evidence_authority_pair,
    evaluate_restore,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)
PROTECTION_AUTHORITY = create_atomic_protection_authority_pair()
RESTORE_AUTHORITY = create_restore_evidence_authority_pair()
_PROTECTION_GATE: ProtectionEvidenceGate | None = None


def _hash(marker: str) -> str:
    return f"sha256:{marker * 64}"


def _hashes() -> EvidenceHashes:
    return EvidenceHashes(
        dataset_hash=_hash("1"),
        strategy_hash=_hash("2"),
        risk_policy_hash=_hash("3"),
        backtest_hash=_hash("4"),
        score_formula_hash=_hash("5"),
        scorecard_hash=_hash("6"),
        promotion_policy_hash=_hash("7"),
        registry_hash=_hash("8"),
    )


def _testnet() -> PromotionTestnetEvidence:
    return PromotionTestnetEvidence(
        calendar_days=30,
        completed_count=30,
        net_return=Decimal("0.02"),
        safety=SafetyIncidentCounts(),
        execution_attestation_id=_hash("9"),
        live_epoch=4,
        risk_policy_epoch=2,
        audit_hash=_hash("d"),
        scenarios=ManualPromotionGate.REQUIRED_SCENARIOS,
    )


def _automated_evidence(
    *,
    exposure: Decimal = Decimal("100"),
    approval_hash: str = _hash("a"),
) -> AutomatedPromotionEvidence:
    return AutomatedPromotionEvidence(
        hashes=_hashes(),
        positive_folds=8,
        total_folds=10,
        dsr_probability=Decimal("0.96"),
        pbo=Decimal("0.10"),
        frozen_score=Decimal("85"),
        holdout=HoldoutEvidence(
            calendar_days=365,
            completed_trades=40,
            base_net_return=Decimal("0.10"),
            stress_net_returns=(
                Decimal("0.08"),
                Decimal("0.07"),
                Decimal("0.06"),
                Decimal("0.05"),
            ),
            profit_factor=Decimal("1.50"),
            sharpe=Decimal("1.20"),
            max_drawdown=Decimal("0.10"),
            liquidation_count=0,
            adl_count=0,
        ),
        registry=RegistryEvidence(True, True, True, True, True),
        testnet=_testnet(),
        bounded_exposure_usdt=exposure,
        approval=ApprovalEvidence(approval_hash),
    )


def _manual_evidence(
    *,
    approval_hash: str = _hash("a"),
) -> ManualPromotionEvidence:
    return ManualPromotionEvidence(
        hashes=_hashes(),
        testnet=_testnet(),
        approval=ApprovalEvidence(approval_hash),
    )


def _restore(*, authority=RESTORE_AUTHORITY):
    start = NOW - timedelta(hours=1)
    return evaluate_restore(
        authority.issuer.issue(
            base_backup_encrypted=True,
            continuous_wal_verified=True,
            pitr_retention_days=35,
            failure_at=start + timedelta(minutes=30),
            latest_recoverable_at=start + timedelta(minutes=28),
            restore_started_at=start + timedelta(minutes=31),
            restore_completed_at=start + timedelta(minutes=56),
            tombstones_applied_at=start + timedelta(minutes=45),
            payload_access_enabled_at=start + timedelta(minutes=46),
            expected_audit_head=_hash("b"),
            restored_audit_head=_hash("b"),
            expected_tombstone_catalog=_hash("c"),
            restored_tombstone_catalog=_hash("c"),
            resurrected_payload_refs=(),
            live_state="LOCKED",
            audit_verified=True,
            gate_reconciled_read_only=True,
        ),
        verifier=authority.verifier,
    )


def _protection(
    gate: ProtectionEvidenceGate | None = None,
) -> ProtectionEvidenceDecision:
    return (gate or _protection_gate()).evaluate(
        ProtectionEvidenceRequest(
            market_type=MarketType.PERPETUAL,
            adapter_hash=_hash("a"),
            schema_hash=_hash("b"),
            policy_hash=_hash("c"),
        )
    )


def _protection_gate() -> ProtectionEvidenceGate:
    global _PROTECTION_GATE
    if _PROTECTION_GATE is not None:
        return _PROTECTION_GATE
    attestation = _protection_attestation()
    _PROTECTION_GATE = ProtectionEvidenceGate(
        (attestation,),
        attestation_verifier=PROTECTION_AUTHORITY.verifier,
    )
    return _PROTECTION_GATE


def _protection_attestation():
    return verify_atomic_protection(
        PROTECTION_AUTHORITY.issuer.issue(
            environment=Environment.TESTNET,
            market_type=MarketType.PERPETUAL,
            binding=ProtectionBinding.POSITION_BOUND,
            price_source=StopPriceSource.MARK_PRICE,
            first_partial_fill=Decimal("2"),
            protected_quantity_during_db_outage=Decimal("2"),
            final_owned_exposure=Decimal("0"),
            reverse_exposure=Decimal("0"),
            database_disconnected_during_probe=True,
            protection_working_during_outage=True,
            exit_reduce_only=True,
            adapter_hash=_hash("a"),
            schema_hash=_hash("b"),
            policy_hash=_hash("c"),
            contract_run_hash=_hash("d"),
        ),
        verifier=PROTECTION_AUTHORITY.verifier,
    )


@dataclass(slots=True)
class _TotpProvider:
    def verify(self, one_time_code: str, *, at: datetime) -> TotpVerification:
        del at
        marker = {"first": "e", "increase": "f"}.get(one_time_code)
        return (
            TotpVerification(True, _hash(marker))
            if marker is not None
            else TotpVerification(False, None)
        )


class _ExposurePause:
    def pause_new_exposure(
        self,
        *,
        reason: str,
        occurred_at: datetime,
        locked_until: datetime,
    ) -> None:
        del reason, occurred_at, locked_until


@dataclass(slots=True)
class _DurableActivationRepository:
    issuer: LiveActivationReceiptIssuer
    commit_permit_verifier: LiveActivationCommitPermitVerifier
    decisions: list[object]
    candidate: BoundedLiveCandidate | None
    receipt: LiveActivationPersistenceReceipt | None
    consumed_challenges: set[str]
    committed_authorizations: list[StepUpAuthorization]

    @classmethod
    def create(
        cls,
        issuer: LiveActivationReceiptIssuer,
        commit_permit_verifier: LiveActivationCommitPermitVerifier,
    ) -> "_DurableActivationRepository":
        return cls(
            issuer,
            commit_permit_verifier,
            [],
            None,
            None,
            set(),
            [],
        )

    def contains_decision(self, decision: object) -> bool:
        return decision in self.decisions

    def current_candidate(
        self,
    ) -> tuple[BoundedLiveCandidate, LiveActivationPersistenceReceipt] | None:
        if self.candidate is None or self.receipt is None:
            return None
        return self.candidate, self.receipt

    def commit_candidate_once(
        self,
        candidate: BoundedLiveCandidate,
        *,
        authorization: StepUpAuthorization,
        commit_permit: LiveActivationCommitPermit,
        authorization_challenge_hash: str,
    ) -> LiveActivationPersistenceReceipt | None:
        self.commit_permit_verifier.verify(commit_permit, candidate=candidate)
        current_hash = (
            None if self.candidate is None else self.candidate.activation_hash
        )
        if (
            authorization_challenge_hash in self.consumed_challenges
            or candidate.prior_candidate_hash != current_hash
        ):
            return None
        self.committed_authorizations.append(authorization)
        self.consumed_challenges.add(authorization_challenge_hash)
        self.candidate = candidate
        self.receipt = self.issuer.issue(
            candidate_hash=candidate.activation_hash,
            authorization_challenge_hash=authorization_challenge_hash,
            prior_candidate_hash=candidate.prior_candidate_hash,
        )
        return self.receipt


@dataclass(slots=True)
class _Harness:
    live_lock: LiveLock
    repository: InMemoryPromotionRepository
    activation_repository: _DurableActivationRepository
    anchors: AnchorCoordinator
    service: LiveActivationService
    step_up: StepUpService


def _harness() -> _Harness:
    live_lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    live_lock.bind_attestation(_hash("9"))
    repository = InMemoryPromotionRepository()
    anchors = AnchorCoordinator(
        chain=AuditChain(),
        tombstones=TombstoneCatalog(),
        worm=InMemoryWormPort(),
    )
    receipts = create_live_activation_receipt_pair()
    commit_permits = create_live_activation_commit_permit_pair()
    activation_repository = _DurableActivationRepository.create(
        receipts.issuer,
        commit_permits.verifier,
    )
    return _Harness(
        live_lock=live_lock,
        repository=repository,
        activation_repository=activation_repository,
        anchors=anchors,
        service=LiveActivationService(
            live_lock=live_lock,
            promotion_repository=repository,
            anchors=anchors,
            activation_repository=activation_repository,
            receipt_verifier=receipts.verifier,
            commit_permit_issuer=commit_permits.issuer,
            protection_evidence_verifier=_protection_gate().verifier,
            restore_evidence_verifier=RESTORE_AUTHORITY.verifier,
        ),
        step_up=StepUpService(
            _TotpProvider(),
            live_lock,
            exposure_pause=_ExposurePause(),
        ),
    )


def _persist_automated(
    harness: _Harness,
    *,
    exposure: Decimal = Decimal("100"),
    approval_hash: str = _hash("a"),
    at: datetime = NOW,
):
    decision = AutomatedPromotionGate().evaluate(
        _automated_evidence(exposure=exposure, approval_hash=approval_hash),
        target=PromotionStage.BOUNDED_LIVE_CANDIDATE,
    )
    harness.repository.append_decision(PersistedPromotionDecision(decision, at))
    harness.activation_repository.decisions.append(decision)
    return decision


def _persist_manual(harness: _Harness, *, at: datetime = NOW):
    decision = ManualPromotionGate().evaluate(_manual_evidence())
    harness.repository.append_decision(PersistedPromotionDecision(decision, at))
    harness.activation_repository.decisions.append(decision)
    return decision


def _request(
    harness: _Harness,
    *,
    kind: ActivationKind = ActivationKind.AUTOMATED,
    exposure: Decimal = Decimal("100"),
    approval_hash: str = _hash("a"),
    operation: StepUpOperation = StepUpOperation.LIVE_UNLOCK,
    current_exposure: Decimal = Decimal("0"),
    code: str = "first",
    at: datetime = NOW,
) -> BoundedLiveActivationRequest:
    decision = (
        _persist_automated(
            harness,
            exposure=exposure,
            approval_hash=approval_hash,
            at=at,
        )
        if kind is ActivationKind.AUTOMATED
        else _persist_manual(harness, at=at)
    )
    target = PromotionStepUpTarget(
        operation=operation,
        execution_attestation_id=_hash("9"),
        promotion_decision_hash=decision.decision_hash,
        approval_event_hash=approval_hash,
        risk_policy_hash=_hash("3"),
        live_epoch=4,
        risk_policy_epoch=2,
        current_exposure_usdt=current_exposure,
        requested_exposure_usdt=exposure,
    )
    challenge = harness.step_up.issue_bound_challenge(target, now=at)
    authorization = harness.step_up.verify_bound_and_consume(
        challenge,
        target=target,
        one_time_code=code,
        now=at,
    )
    permit = harness.anchors.confirm_before(
        AnchorAction.LIVE_EXTERNAL_CHANGE,
        confirmed_at=at,
    )
    restore = _restore()
    return BoundedLiveActivationRequest(
        kind=kind,
        promotion_decision=decision,
        worm_permit=permit,
        restore_evaluation=restore,
        restore_evidence_hash=restore.evidence_hash,
        protection_evidence=_protection(),
        bounded_exposure_usdt=exposure,
        step_up_target=target,
        step_up_authorization=authorization,
        prior_candidate_hash=None,
    )


def test_default_service_stays_locked_without_injected_evidence() -> None:
    live_lock = LiveLock.locked()
    service = LiveActivationService(live_lock=live_lock)

    result = service.request_candidate(None, now=NOW)

    assert result.status is LiveActivationStatus.LOCKED
    assert result.candidate is None
    assert result.missing_evidence == ("activation_evidence_required",)
    assert live_lock.state is LiveState.LOCKED
    assert service.live_send_count == 0


def test_complete_automated_evidence_creates_only_a_non_submitting_candidate() -> None:
    harness = _harness()
    request = _request(harness)

    result = harness.service.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.CANDIDATE
    assert result.candidate is not None
    assert result.candidate.kind is ActivationKind.AUTOMATED
    assert result.candidate.bounded_exposure_usdt == Decimal("100")
    assert result.candidate.promotion_decision_hash == request.promotion_decision.decision_hash
    assert result.candidate.approval_event_hash == _hash("a")
    assert result.candidate.worm_confirmation_ref == request.worm_permit.confirmation_ref
    assert (
        result.candidate.protection_attestation_hash
        == request.protection_evidence.attestation_hash
    )
    assert result.candidate.restore_evidence_hash == request.restore_evaluation.evidence_hash
    assert harness.live_lock.state is LiveState.CANDIDATE
    assert harness.service.live_send_count == 0

    with pytest.raises(LiveAuthorityError, match="live_locked"):
        harness.live_lock.require_submission_authority(
            SubmissionAuthorityEvidence(
                execution_attestation_id=_hash("9"),
                live_epoch=4,
                risk_policy_epoch=2,
                approval_event_hash=_hash("a"),
            )
        )


def test_repository_receives_exact_verified_authorization_and_tuple_hash() -> None:
    harness = _harness()
    request = _request(harness)

    result = harness.service.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.CANDIDATE
    assert result.candidate is not None
    assert request.step_up_target is not None
    assert request.step_up_authorization is not None
    assert harness.activation_repository.committed_authorizations == [
        request.step_up_authorization
    ]
    committed = harness.activation_repository.committed_authorizations[0]
    assert committed is request.step_up_authorization
    assert committed.target_hash == request.step_up_target.target_hash
    assert result.candidate.step_up_authorization_hash == content_hash(
        (
            committed.challenge_hash,
            committed.operation,
            committed.target_hash,
            committed.verified_at.isoformat(),
        )
    )


def test_commit_permit_cannot_be_directly_forged() -> None:
    with pytest.raises(
        PermissionError,
        match="live_activation_commit_permit_factory_required",
    ):
        LiveActivationCommitPermit(
            candidate_hash=_hash("1"),
            promotion_decision_hash=_hash("2"),
            promotion_evidence_hash=_hash("3"),
            worm_confirmation_ref=_hash("4"),
            restore_evidence_hash=_hash("5"),
            protection_attestation_hash=_hash("6"),
            step_up_authorization_hash=_hash("7"),
            prior_candidate_hash=None,
        )


def test_repository_rejects_foreign_commit_permit() -> None:
    harness = _harness()
    request = _request(harness)
    result = harness.service.request_candidate(request, now=NOW)
    assert result.candidate is not None
    assert request.step_up_authorization is not None

    candidate = result.candidate
    foreign = create_live_activation_commit_permit_pair()
    foreign_permit = foreign.issuer.issue(candidate=candidate)
    with pytest.raises(
        PermissionError,
        match="trusted_live_activation_commit_permit_required",
    ):
        harness.activation_repository.commit_candidate_once(
            candidate,
            authorization=request.step_up_authorization,
            commit_permit=foreign_permit,
            authorization_challenge_hash=request.step_up_authorization.challenge_hash,
        )


@pytest.mark.parametrize(
    ("field_name", "mismatched_value"),
    [
        ("activation_hash", _hash("0")),
        ("promotion_decision_hash", _hash("1")),
        ("promotion_evidence_hash", _hash("2")),
        ("worm_confirmation_ref", _hash("3")),
        ("restore_evidence_hash", _hash("4")),
        ("protection_attestation_hash", _hash("5")),
        ("step_up_authorization_hash", _hash("6")),
        ("prior_candidate_hash", _hash("7")),
    ],
)
def test_repository_rejects_commit_permit_field_mismatch(
    field_name: str,
    mismatched_value: str,
) -> None:
    harness = _harness()
    request = _request(harness)
    result = harness.service.request_candidate(request, now=NOW)
    assert result.candidate is not None
    assert request.step_up_authorization is not None

    candidate = result.candidate
    local_pair = create_live_activation_commit_permit_pair()
    local_receipts = create_live_activation_receipt_pair()
    local_repository = _DurableActivationRepository.create(
        local_receipts.issuer,
        local_pair.verifier,
    )
    mismatched_candidate = replace(
        candidate,
        **{field_name: mismatched_value},
    )
    mismatched_permit = local_pair.issuer.issue(candidate=candidate)
    with pytest.raises(
        PermissionError,
        match="trusted_live_activation_commit_permit_required",
    ):
        local_repository.commit_candidate_once(
            mismatched_candidate,
            authorization=request.step_up_authorization,
            commit_permit=mismatched_permit,
            authorization_challenge_hash=request.step_up_authorization.challenge_hash,
        )


def test_process_local_promotion_repository_cannot_create_a_candidate() -> None:
    harness = _harness()
    request = _request(harness)
    process_local_only = LiveActivationService(
        live_lock=harness.live_lock,
        promotion_repository=harness.repository,
        anchors=harness.anchors,
    )

    result = process_local_only.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.LOCKED
    assert result.candidate is None
    assert "durable_live_activation_repository_required" in result.missing_evidence


def test_untrusted_durable_repository_receipt_keeps_live_locked() -> None:
    harness = _harness()
    request = _request(harness)
    foreign_receipts = create_live_activation_receipt_pair()
    harness.activation_repository.issuer = foreign_receipts.issuer

    result = harness.service.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.LOCKED
    assert result.candidate is None
    assert result.missing_evidence == ("trusted_live_activation_receipt_required",)
    assert harness.live_lock.state is LiveState.LOCKED
    assert harness.service.current_candidate is None


def test_restore_evaluation_must_match_the_exact_source_evidence_hash() -> None:
    harness = _harness()
    request = replace(
        _request(harness),
        restore_evidence_hash=_hash("f"),
    )

    result = harness.service.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.LOCKED
    assert result.candidate is None
    assert "restore_evidence_hash_mismatch" in result.missing_evidence


def test_foreign_restore_evaluator_cannot_supply_live_evidence() -> None:
    harness = _harness()
    foreign = create_restore_evidence_authority_pair()
    foreign_evaluation = _restore(authority=foreign)
    request = replace(
        _request(harness),
        restore_evaluation=foreign_evaluation,
        restore_evidence_hash=foreign_evaluation.evidence_hash,
    )

    result = harness.service.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.LOCKED
    assert result.candidate is None
    assert "trusted_restore_evaluation_required" in result.missing_evidence


def test_foreign_protection_gate_cannot_supply_live_evidence() -> None:
    harness = _harness()
    foreign_gate = ProtectionEvidenceGate(
        (_protection_attestation(),),
        attestation_verifier=PROTECTION_AUTHORITY.verifier,
    )
    foreign_decision = _protection(foreign_gate)
    assert (
        foreign_decision.eligibility.value
        == "LIVE_EVIDENCE_ELIGIBLE"
    )
    request = replace(
        _request(harness),
        protection_evidence=foreign_decision,
    )

    result = harness.service.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.LOCKED
    assert result.candidate is None
    assert "trusted_protection_evidence_required" in result.missing_evidence


def test_step_up_authorization_from_another_state_store_is_rejected() -> None:
    harness = _harness()
    request = _request(harness)
    foreign = _harness()
    assert request.step_up_target is not None
    challenge = foreign.step_up.issue_bound_challenge(
        request.step_up_target,
        now=NOW,
    )
    authorization = foreign.step_up.verify_bound_and_consume(
        challenge,
        target=request.step_up_target,
        one_time_code="first",
        now=NOW,
    )

    result = harness.service.request_candidate(
        replace(request, step_up_authorization=authorization),
        now=NOW,
    )

    assert result.status is LiveActivationStatus.LOCKED
    assert result.candidate is None
    assert "trusted_step_up_authorization_required" in result.missing_evidence


def test_complete_manual_execution_evidence_uses_the_separate_manual_gate() -> None:
    harness = _harness()
    request = _request(harness, kind=ActivationKind.MANUAL)

    result = harness.service.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.CANDIDATE
    assert result.candidate is not None
    assert result.candidate.kind is ActivationKind.MANUAL
    assert result.candidate.bounded_exposure_usdt == Decimal("100")
    assert harness.live_lock.state is LiveState.CANDIDATE


@pytest.mark.parametrize(
    ("field", "missing"),
    [
        ("promotion_decision", "promotion_evidence_required"),
        ("worm_permit", "worm_anchor_required"),
        ("restore_evaluation", "restore_evidence_required"),
        ("restore_evidence_hash", "restore_evidence_hash_required"),
        ("protection_evidence", "atomic_protection_evidence_required"),
        ("bounded_exposure_usdt", "bounded_exposure_required"),
        ("step_up_target", "step_up_target_required"),
        ("step_up_authorization", "fresh_step_up_authorization_required"),
    ],
)
def test_each_missing_activation_evidence_keeps_live_locked(
    field: str,
    missing: str,
) -> None:
    harness = _harness()
    request = replace(_request(harness), **{field: None})

    result = harness.service.request_candidate(request, now=NOW)

    assert result.status is LiveActivationStatus.LOCKED
    assert missing in result.missing_evidence
    assert result.candidate is None
    assert harness.live_lock.state is LiveState.LOCKED
    assert harness.service.live_send_count == 0


def test_exposure_increase_requires_a_new_promotion_approval_totp_and_worm_permit() -> None:
    harness = _harness()
    first_request = _request(harness)
    first = harness.service.request_candidate(first_request, now=NOW)
    assert first.candidate is not None

    stale_target = replace(
        first_request.step_up_target,
        operation=StepUpOperation.RISK_LIMIT_INCREASE,
        current_exposure_usdt=Decimal("100"),
        requested_exposure_usdt=Decimal("150"),
    )
    stale_request = replace(
        first_request,
        bounded_exposure_usdt=Decimal("150"),
        step_up_target=stale_target,
        prior_candidate_hash=first.candidate.activation_hash,
    )
    rejected = harness.service.request_candidate(
        stale_request,
        now=NOW + timedelta(seconds=1),
    )
    assert rejected.status is LiveActivationStatus.CANDIDATE
    assert "risk_increase_repromotion_required" in rejected.missing_evidence
    assert harness.service.current_candidate == first.candidate

    increased_request = _request(
        harness,
        exposure=Decimal("150"),
        approval_hash=_hash("f"),
        operation=StepUpOperation.RISK_LIMIT_INCREASE,
        current_exposure=Decimal("100"),
        code="increase",
        at=NOW + timedelta(seconds=2),
    )
    increased_request = replace(
        increased_request,
        prior_candidate_hash=first.candidate.activation_hash,
    )
    increased = harness.service.request_candidate(
        increased_request,
        now=NOW + timedelta(seconds=2),
    )

    assert increased.status is LiveActivationStatus.CANDIDATE
    assert increased.candidate is not None
    assert increased.candidate.bounded_exposure_usdt == Decimal("150")
    assert increased.candidate.activation_hash != first.candidate.activation_hash
    assert increased.candidate.approval_event_hash == _hash("f")
    assert harness.live_lock.state is LiveState.CANDIDATE
    assert harness.service.live_send_count == 0
