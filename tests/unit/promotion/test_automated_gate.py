"""자동 전략 승격 증거 게이트의 경계값과 불변 결속을 검증한다."""

from dataclasses import replace
from decimal import Decimal

import pytest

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

pytestmark = pytest.mark.unit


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


def _holdout() -> HoldoutEvidence:
    return HoldoutEvidence(
        calendar_days=365,
        completed_trades=30,
        base_net_return=Decimal("0.01"),
        stress_net_returns=(
            Decimal("0.009"),
            Decimal("0.008"),
            Decimal("0.007"),
            Decimal("0.006"),
        ),
        profit_factor=Decimal("1.20"),
        sharpe=Decimal("1.00"),
        max_drawdown=Decimal("0.20"),
        liquidation_count=0,
        adl_count=0,
    )


def _registry() -> RegistryEvidence:
    return RegistryEvidence(
        preregistered=True,
        all_attempts_complete=True,
        sequence_matches=True,
        code_and_data_match=True,
        matrix_hash_matches=True,
    )


def _testnet() -> PromotionTestnetEvidence:
    return PromotionTestnetEvidence(
        calendar_days=30,
        completed_count=30,
        net_return=Decimal("0.01"),
        safety=SafetyIncidentCounts(),
        execution_attestation_id=_hash("9"),
        live_epoch=7,
        risk_policy_epoch=5,
        audit_hash=_hash("b"),
    )


def _evidence() -> AutomatedPromotionEvidence:
    return AutomatedPromotionEvidence(
        hashes=_hashes(),
        positive_folds=7,
        total_folds=10,
        dsr_probability=Decimal("0.95"),
        pbo=Decimal("0.20"),
        frozen_score=Decimal("80"),
        holdout=_holdout(),
        registry=_registry(),
        testnet=_testnet(),
        bounded_exposure_usdt=Decimal("100"),
        approval=ApprovalEvidence(approval_event_hash=_hash("a")),
    )


def test_exact_automated_boundaries_create_a_bounded_live_candidate() -> None:
    evidence = _evidence()

    decision = AutomatedPromotionGate().evaluate(
        evidence,
        target=PromotionStage.BOUNDED_LIVE_CANDIDATE,
    )

    assert decision.eligible is True
    assert decision.stage is PromotionStage.BOUNDED_LIVE_CANDIDATE
    assert decision.missing_evidence == ()
    assert decision.evidence_hash == evidence.content_hash
    assert decision.retained_hashes == evidence.hashes
    assert decision.execution_attestation_id == _hash("9")
    assert decision.live_epoch == 7
    assert decision.risk_policy_epoch == 5
    assert decision.approval_event_hash == _hash("a")
    assert decision.bounded_exposure_usdt == Decimal("100")


@pytest.mark.parametrize(
    ("mutate", "missing"),
    [
        (lambda item: replace(item, positive_folds=6), "positive_fold_ratio_below_70_percent"),
        (lambda item: replace(item, positive_folds=11), "positive_fold_count_invalid"),
        (lambda item: replace(item, dsr_probability=Decimal("0.949")), "dsr_below_0_95"),
        (
            lambda item: replace(item, dsr_probability=Decimal("1.01")),
            "dsr_probability_out_of_range",
        ),
        (lambda item: replace(item, pbo=Decimal("0.201")), "pbo_above_0_20"),
        (lambda item: replace(item, pbo=Decimal("-0.01")), "pbo_out_of_range"),
        (
            lambda item: replace(item, frozen_score=Decimal("79.99")),
            "frozen_score_below_80",
        ),
        (
            lambda item: replace(item, frozen_score=Decimal("100.01")),
            "frozen_score_out_of_range",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(item.holdout, calendar_days=364),
            ),
            "holdout_days_below_365",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(item.holdout, completed_trades=29),
            ),
            "holdout_trades_below_30",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(item.holdout, stress_net_returns=(Decimal("0"),)),
            ),
            "holdout_stress_return_not_positive",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(
                    item.holdout,
                    stress_net_returns=(
                        Decimal("0.009"),
                        Decimal("0.008"),
                        Decimal("0.007"),
                    ),
                ),
            ),
            "holdout_stress_scenarios_incomplete",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(item.holdout, profit_factor=Decimal("1.19")),
            ),
            "holdout_profit_factor_below_1_20",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(item.holdout, sharpe=Decimal("0.99")),
            ),
            "holdout_sharpe_below_1_00",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(item.holdout, max_drawdown=Decimal("0.201")),
            ),
            "holdout_mdd_above_0_20",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(item.holdout, max_drawdown=Decimal("-0.01")),
            ),
            "holdout_mdd_out_of_range",
        ),
        (
            lambda item: replace(
                item,
                holdout=replace(item.holdout, liquidation_count=1),
            ),
            "holdout_liquidation_or_adl",
        ),
        (
            lambda item: replace(
                item,
                registry=replace(item.registry, all_attempts_complete=False),
            ),
            "registry_attempts_incomplete",
        ),
        (
            lambda item: replace(
                item,
                testnet=replace(item.testnet, calendar_days=29),
            ),
            "testnet_days_below_30",
        ),
        (
            lambda item: replace(
                item,
                testnet=replace(item.testnet, completed_count=29),
            ),
            "testnet_completed_below_30",
        ),
        (
            lambda item: replace(
                item,
                testnet=replace(
                    item.testnet,
                    safety=SafetyIncidentCounts(duplicate_orders=1),
                ),
            ),
            "testnet_safety_incident",
        ),
        (
            lambda item: replace(item, bounded_exposure_usdt=Decimal("0")),
            "bounded_exposure_required",
        ),
        (lambda item: replace(item, approval=None), "approval_event_required"),
    ],
)
def test_each_missing_automated_gate_is_rejected(mutate, missing: str) -> None:
    decision = AutomatedPromotionGate().evaluate(
        mutate(_evidence()),
        target=PromotionStage.BOUNDED_LIVE_CANDIDATE,
    )

    assert decision.eligible is False
    assert missing in decision.missing_evidence


def test_score_70_is_enough_only_for_testnet_candidate() -> None:
    evidence = replace(
        _evidence(),
        frozen_score=Decimal("70"),
        testnet=None,
        bounded_exposure_usdt=None,
        approval=None,
    )

    decision = AutomatedPromotionGate().evaluate(
        evidence,
        target=PromotionStage.TESTNET_CANDIDATE,
    )

    assert decision.eligible is True


@pytest.mark.parametrize(
    "field",
    [
        "dataset_hash",
        "strategy_hash",
        "risk_policy_hash",
        "backtest_hash",
        "score_formula_hash",
        "scorecard_hash",
        "promotion_policy_hash",
    ],
)
def test_any_immutable_component_change_invalidates_the_existing_candidate(field: str) -> None:
    gate = AutomatedPromotionGate()
    original = _evidence()
    decision = gate.evaluate(original, target=PromotionStage.BOUNDED_LIVE_CANDIDATE)
    changed_hashes = replace(original.hashes, **{field: _hash("f")})
    changed = replace(original, hashes=changed_hashes)

    validation = gate.validate_existing(decision, changed)

    assert validation.valid is False
    assert validation.reason == "promotion_evidence_changed"
