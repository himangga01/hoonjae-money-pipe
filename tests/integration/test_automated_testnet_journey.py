"""승인 artifact부터 testnet 실행·중지·강등·재승격까지의 잠금 여정을 검증한다."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.execution.automation import (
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
from money_pipe.promotion.evidence import (
    ApprovalEvidence,
    AutomatedPromotionEvidence,
    EvidenceHashes,
    HoldoutEvidence,
    RegistryEvidence,
    SafetyIncidentCounts,
    TestnetEvidence as PromotionTestnetEvidence,
)
from money_pipe.promotion.gates import AutomatedPromotionGate, PromotionStage
from money_pipe.promotion.live_lock import LiveLock, LiveState
from money_pipe.promotion.service import (
    InMemoryPromotionRepository,
    PromotionService,
    PromotionServiceError,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 7, 29, 0, 5, tzinfo=UTC)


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
        ),
        bounded_exposure_usdt=Decimal("100"),
        approval=ApprovalEvidence(_hash("a")),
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


def test_approved_artifact_runs_only_testnet_then_halts_and_relocks_on_change() -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    scheduler = AutomationScheduler()
    repository = InMemoryPromotionRepository()
    service = PromotionService(lock, scheduler, repository)
    evidence = _evidence()

    testnet_decision = service.evaluate_automated(
        evidence,
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )
    activation = service.activate_testnet(testnet_decision, _artifact(), now=NOW)
    intent = scheduler.create_intent(
        AutomatedIntentRequest(
            symbol="BTC_USDT",
            market=MarketType.PERPETUAL,
            direction=PositionDirection.LONG,
            exposure_usdt=Decimal("50"),
            planned_loss_usdt=Decimal("0.25"),
        ),
        now=NOW,
    )

    assert activation.environment is Environment.TESTNET
    assert intent.environment is Environment.TESTNET
    assert intent.hashes == evidence.hashes
    assert intent.execution_attestation_id == _hash("9")
    assert scheduler.live_send_count == 0
    assert lock.state is LiveState.LOCKED
    with pytest.raises(AutomationError, match="planned_loss_limit"):
        scheduler.create_intent(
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
    rolled_back = service.rollback_testnet(
        testnet_decision,
        _artifact(),
        now=NOW + timedelta(milliseconds=200),
    )
    assert rolled_back.environment is Environment.TESTNET

    bounded = service.evaluate_automated(
        evidence,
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
        "ROLLBACK",
        "HALT",
    ]


def test_direct_gate_decision_cannot_bypass_durable_service_record() -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    service = PromotionService(lock, AutomationScheduler(), InMemoryPromotionRepository())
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
    service = PromotionService(lock, AutomationScheduler(), InMemoryPromotionRepository())
    rejected = service.evaluate_automated(
        replace(_evidence(), approval=None),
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
    service = PromotionService(lock, AutomationScheduler(), InMemoryPromotionRepository())
    decision = service.evaluate_automated(
        _evidence(),
        target=PromotionStage.BOUNDED_LIVE_CANDIDATE,
        now=NOW,
    )
    lock.relock("synthetic_epoch_change")

    with pytest.raises(PromotionServiceError, match="current_epochs_required"):
        service.mark_bounded_live_candidate(decision, now=NOW)

    assert lock.state is LiveState.LOCKED
