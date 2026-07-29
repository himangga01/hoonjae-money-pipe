"""승인 artifact부터 testnet 실행·중지·강등·재승격까지의 잠금 여정을 검증한다."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.execution.automation import (
    ActiveAutomation,
    AutomatedIntentRequest,
    AutomationError,
    AutomationScheduler,
    ImmutableStrategyArtifact,
)
from money_pipe.promotion.demotion import (
    DemotionAction,
    DemotionEvaluator,
    PromotionIncident,
    RollingPerformanceEvidence,
)
from money_pipe.promotion.authority import (
    create_promotion_evidence_authority_pair,
    create_research_source_authority_pair,
    create_testnet_audit_authority_pair,
)
from money_pipe.promotion.evidence import (
    ApprovalEvidence,
    AutomatedPromotionEvidence,
    EvidenceHashes,
    HoldoutEvidence,
    RegistryEvidence,
    SafetyIncidentCounts,
    TestnetEvidence as PromotionTestnetEvidence,
)
from money_pipe.promotion.gates import (
    AutomatedPromotionGate,
    GateDecision,
    PromotionStage,
)
from money_pipe.promotion.live_lock import LiveLock, LiveState
from money_pipe.promotion.service import (
    ActivationRecord,
    AutomationLifecycleEvent,
    InMemoryPromotionRepository,
    PersistedPromotionDecision,
    PromotionService,
    PromotionServiceError,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 7, 29, 0, 5, tzinfo=UTC)
RESEARCH_SOURCE_AUTHORITY = create_research_source_authority_pair()
TESTNET_AUDIT_AUTHORITY = create_testnet_audit_authority_pair()
EVIDENCE_AUTHORITY = create_promotion_evidence_authority_pair(
    research_source_verifier=RESEARCH_SOURCE_AUTHORITY.verifier,
    testnet_audit_verifier=TESTNET_AUDIT_AUTHORITY.verifier,
)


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


def _evidence() -> AutomatedPromotionEvidence:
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
        testnet=PromotionTestnetEvidence(
            calendar_days=30,
            completed_count=30,
            net_return=Decimal("0.02"),
            safety=SafetyIncidentCounts(),
            execution_attestation_id=_hash("9"),
            live_epoch=4,
            risk_policy_epoch=2,
            audit_hash=_hash("d"),
        ),
        bounded_exposure_usdt=Decimal("100"),
        approval=ApprovalEvidence(_hash("a")),
    )


def _receipt(evidence: AutomatedPromotionEvidence) -> object:
    return EVIDENCE_AUTHORITY.issuer.issue_automated(
        evidence,
        research_source=RESEARCH_SOURCE_AUTHORITY.issuer.issue(
            dataset_hash=evidence.hashes.dataset_hash,
            strategy_hash=evidence.hashes.strategy_hash,
            risk_policy_hash=evidence.hashes.risk_policy_hash,
            research_run_hash=evidence.hashes.backtest_hash,
            research_scorecard_hash=evidence.hashes.scorecard_hash,
            registry_snapshot_hash=evidence.hashes.registry_hash,
        ),
        testnet_audit=(
            None
            if evidence.testnet is None
            else TESTNET_AUDIT_AUTHORITY.issuer.issue(
                audit_hash=evidence.testnet.audit_hash,
            )
        ),
    )


def _promotion_service(
    lock: LiveLock,
    scheduler: AutomationScheduler,
    repository: InMemoryPromotionRepository,
) -> PromotionService:
    return PromotionService(
        lock,
        scheduler,
        repository,
        evidence_verifier=EVIDENCE_AUTHORITY.verifier,
    )


def _artifact() -> ImmutableStrategyArtifact:
    return ImmutableStrategyArtifact(
        hashes=_hashes(),
        environment=Environment.TESTNET,
        execution_attestation_id=_hash("9"),
        live_epoch=4,
        risk_policy_epoch=2,
        max_intent_exposure_usdt=Decimal("100"),
        max_planned_loss_usdt=Decimal("0.50"),
    )


def _intent_request() -> AutomatedIntentRequest:
    return AutomatedIntentRequest(
        symbol="BTC_USDT",
        market=MarketType.PERPETUAL,
        direction=PositionDirection.LONG,
        exposure_usdt=Decimal("50"),
        planned_loss_usdt=Decimal("0.25"),
    )


def _version(
    marker: str,
) -> tuple[AutomatedPromotionEvidence, ImmutableStrategyArtifact]:
    hashes = replace(_hashes(), strategy_hash=_hash(marker))
    return (
        replace(_evidence(), hashes=hashes),
        replace(_artifact(), hashes=hashes),
    )


class _FailingPromotionRepository(InMemoryPromotionRepository):
    def __init__(self) -> None:
        super().__init__()
        self.fail_on: str | None = None

    def append_decision(self, record: PersistedPromotionDecision) -> None:
        if self.fail_on == "decision":
            raise RuntimeError("synthetic_decision_write_failure")
        super().append_decision(record)

    def append_activation(self, record: ActivationRecord) -> None:
        super().append_activation(record)
        if self.fail_on == "activation":
            raise RuntimeError("synthetic_activation_write_failure")

    def append_lifecycle(self, record: AutomationLifecycleEvent) -> None:
        super().append_lifecycle(record)
        if self.fail_on == "lifecycle":
            raise RuntimeError("synthetic_lifecycle_write_failure")


class _CrashBeforeSchedulerApply(AutomationScheduler):
    def activate(
        self,
        artifact: ImmutableStrategyArtifact,
        *,
        promotion_decision_hash: str,
        now: datetime,
        _capability: object | None = None,
    ) -> ActiveAutomation:
        raise RuntimeError("synthetic_crash_before_scheduler_apply")


def test_durable_activation_request_replays_into_recreated_scheduler() -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    repository = InMemoryPromotionRepository()
    crashing = _CrashBeforeSchedulerApply()
    first_service = _promotion_service(lock, crashing, repository)
    decision = first_service.evaluate_automated(
        _receipt(_evidence()),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )

    with pytest.raises(
        RuntimeError,
        match="synthetic_crash_before_scheduler_apply",
    ):
        first_service.activate_testnet(decision, _artifact(), now=NOW)

    requested = repository.current_desired_activation()
    assert requested is not None
    assert requested.artifact_hash == _artifact().artifact_hash
    assert crashing.active is None

    restarted_scheduler = AutomationScheduler()
    _promotion_service(lock, restarted_scheduler, repository)

    assert restarted_scheduler.active is not None
    assert restarted_scheduler.active.activation_hash == requested.activation_hash
    assert restarted_scheduler.live_send_count == 0


@pytest.mark.parametrize("failure", ("decision", "activation", "lifecycle"))
def test_promotion_record_failure_never_leaves_scheduler_active(
    failure: str,
) -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    scheduler = AutomationScheduler()
    repository = _FailingPromotionRepository()
    service = _promotion_service(lock, scheduler, repository)
    operation: Callable[[], object]

    if failure == "decision":
        repository.fail_on = failure
        operation = lambda: service.evaluate_automated(
            _receipt(_evidence()),
            target=PromotionStage.TESTNET_CANDIDATE,
            now=NOW,
        )
    else:
        decision = service.evaluate_automated(
            _receipt(_evidence()),
            target=PromotionStage.TESTNET_CANDIDATE,
            now=NOW,
        )
        repository.fail_on = failure
        operation = lambda: service.activate_testnet(
            decision,
            _artifact(),
            now=NOW,
        )

    with pytest.raises(RuntimeError, match=f"synthetic_{failure}_write_failure"):
        operation()

    assert scheduler.active is None
    assert scheduler.live_send_count == 0
    assert repository.lifecycle_events == []
    if failure != "lifecycle":
        assert repository.activations == []
        assert repository.current_desired_activation() is None
    else:
        requested = repository.current_desired_activation()
        assert requested is not None
        assert requested.artifact_hash == _artifact().artifact_hash

        repository.fail_on = None
        recreated_scheduler = AutomationScheduler()
        _promotion_service(lock, recreated_scheduler, repository)

        assert recreated_scheduler.active is not None
        assert recreated_scheduler.active.activation_hash == requested.activation_hash


def _two_version_service() -> tuple[
    AutomationScheduler,
    InMemoryPromotionRepository,
    PromotionService,
    GateDecision,
    ImmutableStrategyArtifact,
    GateDecision,
    ImmutableStrategyArtifact,
    ActiveAutomation,
]:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    scheduler = AutomationScheduler()
    repository = InMemoryPromotionRepository()
    service = _promotion_service(lock, scheduler, repository)
    first_evidence, first_artifact = _version("b")
    second_evidence, second_artifact = _version("c")
    first_decision = service.evaluate_automated(
        _receipt(first_evidence),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )
    service.activate_testnet(first_decision, first_artifact, now=NOW)
    service.stop(now=NOW + timedelta(milliseconds=100))
    second_decision = service.evaluate_automated(
        _receipt(second_evidence),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW + timedelta(milliseconds=200),
    )
    current = service.activate_testnet(
        second_decision,
        second_artifact,
        now=NOW + timedelta(milliseconds=200),
    )
    return (
        scheduler,
        repository,
        service,
        first_decision,
        first_artifact,
        second_decision,
        second_artifact,
        current,
    )


def test_rollback_rejects_current_artifact_without_stopping_it() -> None:
    (
        scheduler,
        repository,
        service,
        _,
        _,
        current_decision,
        current_artifact,
        current,
    ) = _two_version_service()
    activation_count = len(repository.activations)
    lifecycle_count = len(repository.lifecycle_events)

    with pytest.raises(PromotionServiceError, match="rollback_target_is_current"):
        service.rollback_testnet(
            current_decision,
            current_artifact,
            now=NOW + timedelta(milliseconds=300),
        )

    assert scheduler.active is current
    assert len(repository.activations) == activation_count
    assert len(repository.lifecycle_events) == lifecycle_count


def test_rollback_rejects_never_activated_target_without_stopping_current() -> None:
    scheduler, repository, service, *_, current = _two_version_service()
    evidence, artifact = _version("d")
    decision = service.evaluate_automated(
        _receipt(evidence),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW + timedelta(milliseconds=300),
    )
    activation_count = len(repository.activations)
    lifecycle_count = len(repository.lifecycle_events)

    with pytest.raises(
        PromotionServiceError,
        match="rollback_target_not_previously_activated",
    ):
        service.rollback_testnet(
            decision,
            artifact,
            now=NOW + timedelta(milliseconds=400),
        )

    assert scheduler.active is current
    assert len(repository.activations) == activation_count
    assert len(repository.lifecycle_events) == lifecycle_count


def test_rollback_switches_to_a_distinct_previously_approved_activation() -> None:
    (
        scheduler,
        repository,
        service,
        prior_decision,
        prior_artifact,
        *_,
    ) = _two_version_service()

    rolled_back = service.rollback_testnet(
        prior_decision,
        prior_artifact,
        now=NOW + timedelta(milliseconds=300),
    )

    assert scheduler.active is rolled_back
    assert rolled_back.artifact == prior_artifact
    assert repository.activations[-1].artifact_hash == prior_artifact.artifact_hash
    assert repository.activations[-1].rollback is True
    assert repository.lifecycle_events[-1].action == "ROLLBACK"
    assert scheduler.live_send_count == 0


@pytest.mark.parametrize(
    "mutation",
    (
        "attestation",
        "live_epoch",
        "risk_policy_epoch",
        "decision_record",
        "activation_record",
    ),
)
def test_service_intent_rechecks_current_and_persisted_activation_bindings(
    mutation: str,
) -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    scheduler = AutomationScheduler()
    repository = InMemoryPromotionRepository()
    service = _promotion_service(lock, scheduler, repository)
    decision = service.evaluate_automated(
        _receipt(_evidence()),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )
    service.activate_testnet(decision, _artifact(), now=NOW)

    if mutation == "attestation":
        lock.bind_attestation(_hash("e"))
    elif mutation == "live_epoch":
        lock.relock("synthetic_live_epoch_change")
    elif mutation == "risk_policy_epoch":
        with lock._transaction() as state:
            state.risk_policy_epoch += 1
    elif mutation == "decision_record":
        repository.decisions.clear()
    else:
        repository.activations.clear()

    with pytest.raises(PromotionServiceError, match="repromotion_required"):
        service.create_automated_intent(
            _intent_request(),
            now=NOW + timedelta(seconds=1),
        )

    assert scheduler.active is None
    assert lock.state is LiveState.LOCKED
    assert scheduler.live_send_count == 0


def test_service_managed_scheduler_rejects_direct_intent_bypass() -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    scheduler = AutomationScheduler()
    repository = InMemoryPromotionRepository()
    service = _promotion_service(lock, scheduler, repository)
    decision = service.evaluate_automated(
        _receipt(_evidence()),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )
    service.activate_testnet(decision, _artifact(), now=NOW)

    with pytest.raises(
        AutomationError,
        match="automation_service_capability_required",
    ):
        scheduler.create_intent(
            _intent_request(),
            now=NOW + timedelta(seconds=1),
        )

    assert scheduler.active is not None
    assert scheduler.live_send_count == 0


def test_approved_artifact_runs_only_testnet_then_halts_and_relocks_on_change() -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    scheduler = AutomationScheduler()
    repository = InMemoryPromotionRepository()
    service = _promotion_service(lock, scheduler, repository)
    evidence = _evidence()

    testnet_decision = service.evaluate_automated(
        _receipt(evidence),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )
    activation = service.activate_testnet(testnet_decision, _artifact(), now=NOW)
    intent = service.create_automated_intent(
        _intent_request(),
        now=NOW,
    )

    assert activation.environment is Environment.TESTNET
    assert intent.environment is Environment.TESTNET
    assert intent.hashes == evidence.hashes
    assert intent.execution_attestation_id == _hash("9")
    assert scheduler.live_send_count == 0
    assert lock.state is LiveState.LOCKED
    with pytest.raises(AutomationError, match="planned_loss_limit"):
        service.create_automated_intent(
            AutomatedIntentRequest(
                symbol="BTC_USDT",
                market=MarketType.PERPETUAL,
                direction=PositionDirection.LONG,
                exposure_usdt=Decimal("50"),
                planned_loss_usdt=Decimal("0.51"),
            ),
            now=NOW,
        )

    stopped = service.stop(now=NOW + timedelta(milliseconds=100))
    assert stopped is not None
    assert scheduler.active is None
    replacement_evidence, replacement_artifact = _version("e")
    replacement_decision = service.evaluate_automated(
        _receipt(replacement_evidence),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW + timedelta(milliseconds=150),
    )
    service.activate_testnet(
        replacement_decision,
        replacement_artifact,
        now=NOW + timedelta(milliseconds=150),
    )
    rolled_back = service.rollback_testnet(
        testnet_decision,
        _artifact(),
        now=NOW + timedelta(milliseconds=200),
    )
    assert rolled_back.environment is Environment.TESTNET

    bounded = service.evaluate_automated(
        _receipt(evidence),
        target=PromotionStage.BOUNDED_LIVE_CANDIDATE,
        now=NOW + timedelta(seconds=1),
    )
    service.mark_bounded_live_candidate(bounded, now=NOW + timedelta(seconds=1))
    assert lock.state is LiveState.CANDIDATE
    assert scheduler.live_send_count == 0

    changed = replace(
        evidence,
        hashes=replace(evidence.hashes, strategy_hash=_hash("f")),
    )
    assert service.revalidate_candidate(bounded, changed) is False
    assert lock.state is LiveState.LOCKED
    assert lock.live_epoch == 5

    rolling = RollingPerformanceEvidence(
        live_started_at=NOW - timedelta(days=100),
        evaluated_at=NOW,
        observation_days=30,
        completed_trades=30,
        net_return=Decimal("0.01"),
        profit_factor=Decimal("1.10"),
        rolling_score=Decimal("80"),
        score_formula_version="ROLLING_SCORE_V1",
    )
    halt = DemotionEvaluator().evaluate(
        rolling,
        incidents=frozenset({PromotionIncident.STOP_LOSS_FAILURE}),
    )
    assert halt.action is DemotionAction.HALT
    service.apply_demotion(halt, now=NOW + timedelta(seconds=2))
    assert scheduler.active is None
    assert scheduler.live_send_count == 0
    assert all(record.environment is Environment.TESTNET for record in repository.activations)
    assert [event.action for event in repository.lifecycle_events] == [
        "ACTIVATE",
        "STOP",
        "ACTIVATE",
        "ROLLBACK",
        "HALT",
    ]


def test_direct_gate_decision_cannot_bypass_durable_service_record() -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    service = _promotion_service(
        lock,
        AutomationScheduler(),
        InMemoryPromotionRepository(),
    )
    direct = AutomatedPromotionGate().evaluate(
        _evidence(),
        target=PromotionStage.BOUNDED_LIVE_CANDIDATE,
    )

    with pytest.raises(PromotionServiceError, match="persisted_promotion_decision_required"):
        service.mark_bounded_live_candidate(direct, now=NOW)

    assert lock.state is LiveState.LOCKED


def test_mutated_copy_of_a_persisted_rejection_cannot_become_a_candidate() -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    service = _promotion_service(
        lock,
        AutomationScheduler(),
        InMemoryPromotionRepository(),
    )
    rejected = service.evaluate_automated(
        _receipt(replace(_evidence(), approval=None)),
        target=PromotionStage.BOUNDED_LIVE_CANDIDATE,
        now=NOW,
    )
    forged = replace(
        rejected,
        eligible=True,
        stage=PromotionStage.BOUNDED_LIVE_CANDIDATE,
        missing_evidence=(),
    )

    with pytest.raises(PromotionServiceError, match="persisted_promotion_decision_required"):
        service.mark_bounded_live_candidate(forged, now=NOW)

    assert lock.state is LiveState.LOCKED


def test_epoch_change_rejects_an_old_bounded_live_candidate() -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    service = _promotion_service(
        lock,
        AutomationScheduler(),
        InMemoryPromotionRepository(),
    )
    decision = service.evaluate_automated(
        _receipt(_evidence()),
        target=PromotionStage.BOUNDED_LIVE_CANDIDATE,
        now=NOW,
    )
    lock.relock("synthetic_epoch_change")

    with pytest.raises(PromotionServiceError, match="current_epochs_required"):
        service.mark_bounded_live_candidate(decision, now=NOW)

    assert lock.state is LiveState.LOCKED
