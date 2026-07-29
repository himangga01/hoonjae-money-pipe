"""수동 실거래 안전 게이트가 자동 전략 수익성 게이트와 분리됨을 검증한다."""

from dataclasses import replace
from decimal import Decimal

import pytest

from money_pipe.promotion.evidence import (
    ApprovalEvidence,
    EvidenceHashes,
    ManualPromotionEvidence,
    SafetyIncidentCounts,
    TestnetEvidence as PromotionTestnetEvidence,
)
from money_pipe.promotion.gates import ManualPromotionGate

pytestmark = pytest.mark.unit

REQUIRED_SCENARIOS = frozenset(
    {
        "spot_buy",
        "spot_sell",
        "perpetual_long",
        "perpetual_short",
        "partial_fill",
        "cancel_fill_race",
        "stop_to_zero",
        "reconnect",
        "restart",
        "kill_switch",
    }
)


def _hash(marker: str) -> str:
    return f"sha256:{marker * 64}"


def _evidence() -> ManualPromotionEvidence:
    return ManualPromotionEvidence(
        hashes=EvidenceHashes(
            dataset_hash=_hash("1"),
            strategy_hash=_hash("2"),
            risk_policy_hash=_hash("3"),
            backtest_hash=_hash("4"),
            score_formula_hash=_hash("5"),
            scorecard_hash=_hash("6"),
            promotion_policy_hash=_hash("7"),
            registry_hash=_hash("8"),
        ),
        testnet=PromotionTestnetEvidence(
            calendar_days=30,
            completed_count=30,
            net_return=Decimal("-999"),
            safety=SafetyIncidentCounts(),
            execution_attestation_id=_hash("9"),
            live_epoch=7,
            risk_policy_epoch=5,
            audit_hash=_hash("b"),
            scenarios=REQUIRED_SCENARIOS,
        ),
        approval=ApprovalEvidence(approval_event_hash=_hash("a")),
    )


def test_manual_gate_accepts_complete_execution_safety_without_profitability() -> None:
    decision = ManualPromotionGate().evaluate(_evidence())

    assert decision.eligible is True
    assert decision.missing_evidence == ()
    assert decision.decision_type == "MANUAL_LIVE_ENGINE"


@pytest.mark.parametrize(
    ("testnet", "approval", "missing"),
    [
        (
            replace(_evidence().testnet, calendar_days=29),
            _evidence().approval,
            "manual_testnet_days_below_30",
        ),
        (
            replace(_evidence().testnet, completed_count=29),
            _evidence().approval,
            "manual_testnet_intents_below_30",
        ),
        (
            replace(
                _evidence().testnet,
                scenarios=REQUIRED_SCENARIOS - {"kill_switch"},
            ),
            _evidence().approval,
            "manual_scenario_missing:kill_switch",
        ),
        (
            replace(
                _evidence().testnet,
                safety=SafetyIncidentCounts(unresolved_mismatches=1),
            ),
            _evidence().approval,
            "manual_testnet_safety_incident",
        ),
        (_evidence().testnet, None, "approval_event_required"),
    ],
)
def test_manual_gate_rejects_each_execution_safety_gap(testnet, approval, missing: str) -> None:
    decision = ManualPromotionGate().evaluate(
        replace(_evidence(), testnet=testnet, approval=approval)
    )

    assert decision.eligible is False
    assert missing in decision.missing_evidence
