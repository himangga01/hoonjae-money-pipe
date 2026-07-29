"""승격 증거·결정·자동화 desired state의 영속 경계를 검증한다."""

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from money_pipe.config import Environment
from money_pipe.execution.automation import (
    AutomationScheduler,
    ImmutableStrategyArtifact,
)
from money_pipe.persistence.models import (
    AutomationActivationRow,
    AutomationDesiredStateRow,
    AutomationLifecycleRow,
    AutomationTransitionRow,
    DurablePromotionDecisionRow,
    PromotionEvidenceSnapshotRow,
)
from money_pipe.persistence.promotion import (
    PromotionPersistenceError,
    SqlAlchemyPromotionRepository,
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
from money_pipe.promotion.gates import PromotionStage
from money_pipe.promotion.live_lock import LiveLock
from money_pipe.promotion.service import (
    PersistedPromotionDecision,
    PromotionService,
    PromotionServiceError,
)

NOW = datetime(2026, 7, 29, 8, 30, tzinfo=UTC)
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
            completed_trades=60,
            base_net_return=Decimal("0.12"),
            stress_net_returns=(
                Decimal("0.10"),
                Decimal("0.08"),
                Decimal("0.06"),
                Decimal("0.04"),
            ),
            profit_factor=Decimal("1.5"),
            sharpe=Decimal("1.1"),
            max_drawdown=Decimal("0.08"),
            liquidation_count=0,
            adl_count=0,
        ),
        registry=RegistryEvidence(True, True, True, True, True),
        testnet=PromotionTestnetEvidence(
            calendar_days=30,
            completed_count=60,
            net_return=Decimal("0.03"),
            safety=SafetyIncidentCounts(),
            execution_attestation_id=_hash("9"),
            live_epoch=4,
            risk_policy_epoch=2,
            audit_hash=_hash("c"),
            scenarios=frozenset(
                {
                    "duplicate_order",
                    "partial_fill",
                    "reconnect",
                    "stop_loss",
                    "kill_switch",
                }
            ),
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
        max_planned_loss_usdt=Decimal("1"),
    )


def _receipt(
    evidence: AutomatedPromotionEvidence | None = None,
) -> object:
    selected = evidence or _evidence()
    return EVIDENCE_AUTHORITY.issuer.issue_automated(
        selected,
        research_source=RESEARCH_SOURCE_AUTHORITY.issuer.issue(
            dataset_hash=selected.hashes.dataset_hash,
            strategy_hash=selected.hashes.strategy_hash,
            risk_policy_hash=selected.hashes.risk_policy_hash,
            research_run_hash=selected.hashes.backtest_hash,
            research_scorecard_hash=selected.hashes.scorecard_hash,
            registry_snapshot_hash=selected.hashes.registry_hash,
        ),
        testnet_audit=(
            None
            if selected.testnet is None
            else TESTNET_AUDIT_AUTHORITY.issuer.issue(
                audit_hash=selected.testnet.audit_hash,
            )
        ),
    )


@pytest.fixture
def repository() -> Iterator[SqlAlchemyPromotionRepository]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    tables = (
        PromotionEvidenceSnapshotRow.__table__,
        DurablePromotionDecisionRow.__table__,
        AutomationActivationRow.__table__,
        AutomationTransitionRow.__table__,
        AutomationLifecycleRow.__table__,
        AutomationDesiredStateRow.__table__,
    )
    for table in tables:
        table.create(engine)
    try:
        yield SqlAlchemyPromotionRepository(
            sessionmaker(engine, expire_on_commit=False)
        )
    finally:
        engine.dispose()


def test_persisted_desired_activation_rehydrates_a_recreated_scheduler(
    repository: SqlAlchemyPromotionRepository,
) -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    first_scheduler = AutomationScheduler()
    first = PromotionService(
        lock,
        first_scheduler,
        repository,
        evidence_verifier=EVIDENCE_AUTHORITY.verifier,
    )
    decision = first.evaluate_automated(
        _receipt(),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )

    activated = first.activate_testnet(decision, _artifact(), now=NOW)
    recreated_scheduler = AutomationScheduler()
    PromotionService(
        lock,
        recreated_scheduler,
        repository,
        evidence_verifier=EVIDENCE_AUTHORITY.verifier,
    )

    assert recreated_scheduler.active is not None
    assert recreated_scheduler.active.activation_hash == activated.activation_hash
    assert repository.contains_decision(decision)
    assert repository.contains_activation_hash(activated.activation_hash)


def test_persisted_snapshot_preserves_the_complete_source_graph(
    repository: SqlAlchemyPromotionRepository,
) -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    evidence = _evidence()
    service = PromotionService(
        lock,
        AutomationScheduler(),
        repository,
        evidence_verifier=EVIDENCE_AUTHORITY.verifier,
    )

    decision = service.evaluate_automated(
        _receipt(evidence),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )

    with repository._sessions() as session:  # noqa: SLF001
        row = session.get(PromotionEvidenceSnapshotRow, decision.evidence_hash)
        assert row is not None
        snapshot = json.loads(row.canonical_json)
    assert evidence.testnet is not None
    assert snapshot["hashes"]["dataset_hash"] == evidence.hashes.dataset_hash
    assert snapshot["hashes"]["strategy_hash"] == evidence.hashes.strategy_hash
    assert snapshot["hashes"]["risk_policy_hash"] == (
        evidence.hashes.risk_policy_hash
    )
    assert snapshot["hashes"]["backtest_hash"] == evidence.hashes.backtest_hash
    assert snapshot["hashes"]["scorecard_hash"] == evidence.hashes.scorecard_hash
    assert snapshot["hashes"]["registry_hash"] == evidence.hashes.registry_hash
    assert snapshot["testnet"]["audit_hash"] == evidence.testnet.audit_hash


def test_repository_rejects_decision_without_bound_authoritative_evidence(
    repository: SqlAlchemyPromotionRepository,
) -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    service = PromotionService(
        lock,
        AutomationScheduler(),
        repository,
        evidence_verifier=EVIDENCE_AUTHORITY.verifier,
    )
    decision = service.evaluate_automated(
        _receipt(),
        target=PromotionStage.TESTNET_CANDIDATE,
        now=NOW,
    )
    forged = replace(decision, evidence_hash=_hash("f"))

    with pytest.raises(
        PromotionPersistenceError,
        match="authoritative_promotion_evidence_required",
    ):
        repository.append_decision(PersistedPromotionDecision(forged, NOW))


def test_service_rejects_raw_self_reported_promotion_evidence(
    repository: SqlAlchemyPromotionRepository,
) -> None:
    lock = LiveLock.locked(live_epoch=4, risk_policy_epoch=2)
    lock.bind_attestation(_hash("9"))
    service = PromotionService(lock, AutomationScheduler(), repository)

    with pytest.raises(
        PromotionServiceError,
        match="trusted_promotion_evidence_receipt_required",
    ):
        service.evaluate_automated(
            _evidence(),
            target=PromotionStage.TESTNET_CANDIDATE,
            now=NOW,
        )
