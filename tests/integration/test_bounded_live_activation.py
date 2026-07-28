"""전체 증거가 결속된 경우에만 bounded-live 후보를 만드는 여정을 검증한다."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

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
)
from money_pipe.promotion.gates import (
    AutomatedPromotionGate,
    ManualPromotionGate,
    PromotionStage,
)
from money_pipe.promotion.live_activation import (
    ActivationKind,
    BoundedLiveActivationRequest,
    LiveActivationService,
    LiveActivationStatus,
)
from money_pipe.promotion.live_lock import (
    LiveAuthorityError,
    LiveLock,
    LiveState,
    SubmissionAuthorityEvidence,
)
from money_pipe.promotion.protection_evidence import (
    ProtectionEvidenceDecision,
    ProtectionEligibility,
)
from money_pipe.promotion.service import (
    InMemoryPromotionRepository,
    PersistedPromotionDecision,
)
from money_pipe.promotion.step_up import (
    PromotionStepUpTarget,
    StepUpOperation,
    StepUpService,
    TotpVerification,
)
from money_pipe.security.recovery import RestoreEvidence, evaluate_restore

pytestmark = pytest.mark.integration

NOW = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)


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


def _restore():
    start = NOW - timedelta(hours=1)
    return evaluate_restore(
        RestoreEvidence(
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
        )
    )


def _protection() -> ProtectionEvidenceDecision:
    return ProtectionEvidenceDecision(
        eligibility=ProtectionEligibility.LIVE_EVIDENCE_ELIGIBLE,
        reason_code=None,
        attestation_hash=_hash("d"),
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


@dataclass(slots=True)
class _Harness:
    live_lock: LiveLock
    repository: InMemoryPromotionRepository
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
    return _Harness(
        live_lock=live_lock,
        repository=repository,
        anchors=anchors,
        service=LiveActivationService(
            live_lock=live_lock,
            promotion_repository=repository,
            anchors=anchors,
        ),
        step_up=StepUpService(_TotpProvider(), live_lock),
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
    return decision


def _persist_manual(harness: _Harness, *, at: datetime = NOW):
    decision = ManualPromotionGate().evaluate(_manual_evidence())
    harness.repository.append_decision(PersistedPromotionDecision(decision, at))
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
    return BoundedLiveActivationRequest(
        kind=kind,
        promotion_decision=decision,
        worm_permit=permit,
        restore_evaluation=_restore(),
        restore_evidence_hash=_hash("b"),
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
    assert result.candidate.protection_attestation_hash == _hash("d")
    assert result.candidate.restore_evidence_hash == _hash("b")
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
