"""Promotion service authority is mandatory for scheduler mutations."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.execution.automation import (
    AutomationError,
    AutomationScheduler,
    ImmutableStrategyArtifact,
)
from money_pipe.promotion.evidence import EvidenceHashes

NOW = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)


def _hash(marker: str) -> str:
    return f"sha256:{marker * 64}"


def _artifact() -> ImmutableStrategyArtifact:
    return ImmutableStrategyArtifact(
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
        environment=Environment.TESTNET,
        execution_attestation_id=_hash("9"),
        live_epoch=4,
        risk_policy_epoch=2,
        max_intent_exposure_usdt=Decimal("100"),
        max_planned_loss_usdt=Decimal("0.50"),
    )


def test_unbound_scheduler_rejects_every_direct_mutation() -> None:
    scheduler = AutomationScheduler()

    with pytest.raises(
        AutomationError,
        match="automation_service_capability_required",
    ):
        scheduler.activate(
            _artifact(),
            promotion_decision_hash=_hash("a"),
            now=NOW,
        )
    with pytest.raises(
        AutomationError,
        match="automation_service_capability_required",
    ):
        scheduler.stop()

    assert scheduler.active is None
