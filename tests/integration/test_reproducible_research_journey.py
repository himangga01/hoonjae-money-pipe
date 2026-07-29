"""dataset→trials→folds→holdout→scorecard 재현 연구 여정."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.research.costs import CostScenarioName
from money_pipe.research.dataset import MarketKind
from money_pipe.research.manifest import (
    DatasetFile,
    DatasetManifest,
    EvaluationManifest,
    ManifestError,
    TimeRange,
)
from money_pipe.research.score import HardGateMetrics, ScoreInputs
from money_pipe.research.service import ResearchRunRequest, ReproducibleResearchService
from money_pipe.research.splits import (
    HoldoutState,
    OfflineInMemoryHoldoutConsumptionStore,
    bind_holdout_receipt,
    build_research_plan,
)
from money_pipe.research.trials import TrialDefinition, TrialRegistry
from money_pipe.reporting.scorecard import render_research_scorecard

HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"
HASH_C = f"sha256:{'c' * 64}"
HASH_D = f"sha256:{'d' * 64}"


def _at(year: int, month: int = 1, day: int = 1) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


def _approved_oos_dates(plan: object) -> tuple[datetime, ...]:
    dates: list[datetime] = []
    for fold in plan.folds:
        current = fold.oos.start
        while current < fold.oos.end:
            dates.append(current)
            current += timedelta(days=1)
    return tuple(dates)


def _request(
    *,
    return_dates: tuple[datetime, ...] | None = None,
) -> ResearchRunRequest:
    file = DatasetFile(
        path="btc/all.parquet",
        byte_length=1000,
        sha256=HASH_A,
        row_count=200,
        schema_fingerprint=HASH_B,
        event_time_start=_at(2018),
        event_time_end=_at(2026),
        available_at_start=_at(2018),
        available_at_end=_at(2026),
    )
    dataset = DatasetManifest(
        source="gate",
        market="BTC_USDT",
        market_kind=MarketKind.SPOT,
        cutoff_at=_at(2026),
        files=(file,),
        ingestion_commit=HASH_A,
        image_digest=HASH_B,
        writer="duckdb",
        writer_version="1.5.4",
        writer_options=("data_page_v2", "zstd"),
        timezone="UTC",
    )
    plan = build_research_plan(
        dataset_range=TimeRange(_at(2018), _at(2026)),
        lookback_days=10,
        max_holding_days=5,
    )
    evaluation = EvaluationManifest(
        dataset_id=dataset.dataset_id,
        strategy_hash=HASH_C,
        risk_policy_hash=HASH_D,
        risk_policy_version="RISK_V1",
        cost_model_hash=HASH_A,
        cost_model_version="COST_STRESS_V1",
        engine_version="OHLCV_FALLBACK_V1",
        oos_segments=tuple(fold.oos for fold in plan.folds),
        holdout=plan.holdout,
        purge_days=plan.folds[0].purge_days,
        embargo_days=plan.folds[0].embargo_days,
        normalized_capital=Decimal("1"),
        starts_flat=True,
        ends_flat=True,
    )
    definitions = tuple(
        TrialDefinition(
            trial_id=f"trial-{index:02d}",
            parameters=(("lookback", str(index + 1)),),
        )
        for index in range(10)
    )
    registry = TrialRegistry.preregister(
        family_id="trend",
        search_space=(("lookback", tuple(str(index + 1) for index in range(10))),),
        selection_rule="lowest-id-on-equal-sharpe",
        expected_trials=definitions,
        code_hash=HASH_C,
        data_hash=dataset.dataset_id,
        registered_at=_at(2024),
    )
    dates = return_dates or _approved_oos_dates(plan)
    for column, definition in enumerate(definitions):
        attempt_id = f"attempt-{column:02d}"
        registry.start_attempt(
            trial_id=definition.trial_id,
            attempt_id=attempt_id,
            code_hash=HASH_C,
            data_hash=dataset.dataset_id,
        )
        registry.complete_attempt(
            attempt_id,
            daily_returns=tuple(
                (
                    date,
                    Decimal("0.001")
                    if (row + column) % 3
                    else Decimal("-0.0005"),
                )
                for row, date in enumerate(dates)
            ),
        )
    return ResearchRunRequest(
        dataset_manifest=dataset,
        expected_dataset_id=dataset.dataset_id,
        evaluation_manifest=evaluation,
        plan=plan,
        holdout_store=OfflineInMemoryHoldoutConsumptionStore(),
        offline_test_only=True,
        registry=registry,
        candidate_trial_id="trial-00",
        holdout_completed_trades=30,
        score_inputs=ScoreInputs(
            cagr=Decimal("0.25"),
            max_drawdown=Decimal("0.10"),
            calmar=Decimal("2.5"),
            profit_factor=Decimal("1.5"),
            positive_walk_forward_ratio=Decimal("0.75"),
            largest_positive_segment_share=Decimal("0.25"),
            base_net_return=Decimal("0.20"),
            required_stress_returns=(
                (CostScenarioName.A, Decimal("0.18")),
                (CostScenarioName.B, Decimal("0.15")),
                (CostScenarioName.C, Decimal("0.12")),
                (CostScenarioName.D, Decimal("0.10")),
            ),
            completed_trades=100,
            unfillable_order_ratio=Decimal("0.05"),
            free_parameter_count=1,
            risk_policy_version="RISK_V1",
        ),
        hard_gates=HardGateMetrics(
            sharpe=Decimal("1.1"),
            profit_factor=Decimal("1.5"),
            max_drawdown=Decimal("0.10"),
            dsr_probability=None,
            pbo_probability=None,
            holdout_completed_trades=30,
            base_and_stress_returns=(
                (CostScenarioName.BASE, Decimal("0.20")),
                (CostScenarioName.A, Decimal("0.18")),
                (CostScenarioName.B, Decimal("0.15")),
                (CostScenarioName.C, Decimal("0.12")),
                (CostScenarioName.D, Decimal("0.10")),
            ),
            liquidation_count=0,
            adl_count=0,
        ),
        event_records=({"event": "fill", "quantity": "1"},),
        trade_records=({"trial_id": "trial-00", "pnl": "10"},),
        daily_return_records=tuple(
            {"date": date.isoformat(), "return": "0.001"}
            for date in dates
        ),
    )


def test_golden_research_run_is_reproducible_and_scorecard_is_secret_safe() -> None:
    first = ReproducibleResearchService().run(_request())
    second = ReproducibleResearchService().run(_request())

    assert first.run_hash == second.run_hash
    assert first.event_hash == second.event_hash
    assert first.trade_hash == second.trade_hash
    assert first.daily_return_hash == second.daily_return_hash
    assert first.scorecard.scorecard_hash == second.scorecard.scorecard_hash
    rendered = render_research_scorecard(first.scorecard)
    assert rendered.startswith("[연구 점수표]")
    assert "dataset=sha256:" in rendered
    assert "api_key" not in rendered.lower()
    assert "token" not in rendered.lower()


def test_scorecard_binds_full_score_gate_and_holdout_receipt_inputs() -> None:
    result = ReproducibleResearchService().run(_request())
    payload = result.scorecard.payload()

    assert payload["score_inputs"] == {
        "base_net_return": "0.2",
        "cagr": "0.25",
        "calmar": "2.5",
        "completed_trades": 100,
        "free_parameter_count": 1,
        "largest_positive_segment_share": "0.25",
        "max_drawdown": "0.1",
        "positive_walk_forward_ratio": "0.75",
        "profit_factor": "1.5",
        "required_stress_returns": [
            ["A", "0.18"],
            ["B", "0.15"],
            ["C", "0.12"],
            ["D", "0.1"],
        ],
        "risk_policy_version": "RISK_V1",
        "unfillable_order_ratio": "0.05",
    }
    hard_gate_metrics = payload["hard_gate_metrics"]
    assert hard_gate_metrics["dsr_probability"] == payload["dsr_probability"]
    assert hard_gate_metrics["pbo_probability"] == payload["pbo_probability"]
    assert hard_gate_metrics["base_and_stress_returns"][0] == ["BASE", "0.2"]
    assert payload["holdout"]["dataset_id"] == result.scorecard.dataset_id
    assert payload["holdout"]["evaluation_id"] == result.scorecard.evaluation_id
    assert payload["holdout"]["receipt_hash"].startswith("sha256:")
    assert payload["holdout"]["source_type"] == "HOLDOUT_CONSUMPTION_V2"


def test_scorecard_rejects_a_tampered_holdout_receipt_hash() -> None:
    result = ReproducibleResearchService().run(_request())
    tampered_receipt = replace(
        result.scorecard.holdout_receipt,
        receipt_hash=HASH_A,
    )

    with pytest.raises(ManifestError, match="canonical_holdout_receipt_required"):
        replace(result.scorecard, holdout_receipt=tampered_receipt)


@pytest.mark.parametrize(
    "mutation",
    (
        {"completed_trades": 29, "minimum_trades": 30},
        {"state": HoldoutState.CONSUMED},
    ),
)
def test_scorecard_rejects_rehashed_holdout_receipt_with_invalid_invariants(
    mutation: dict[str, object],
) -> None:
    result = ReproducibleResearchService().run(_request())
    receipt = replace(result.scorecard.holdout_receipt, **mutation)
    forged = bind_holdout_receipt(
        receipt,
        evaluation_id=receipt.evaluation_id or "",
        dataset_id=receipt.dataset_id or "",
        risk_policy_hash=receipt.risk_policy_hash or "",
        minimum_trades=receipt.minimum_trades or 0,
    )

    with pytest.raises(ManifestError, match="canonical_holdout_receipt_required"):
        replace(result.scorecard, holdout_receipt=forged)


def test_scorecard_rejects_holdout_trade_count_that_disagrees_with_hard_gates() -> None:
    result = ReproducibleResearchService().run(_request())
    receipt = result.scorecard.holdout_receipt
    changed = replace(receipt, completed_trades=31)
    rebound = bind_holdout_receipt(
        changed,
        evaluation_id=changed.evaluation_id or "",
        dataset_id=changed.dataset_id or "",
        risk_policy_hash=changed.risk_policy_hash or "",
        minimum_trades=changed.minimum_trades or 0,
    )

    with pytest.raises(ManifestError, match="holdout_hard_gate_binding_mismatch"):
        replace(result.scorecard, holdout_receipt=rebound)


def test_scorecard_rejects_hidden_or_invented_failure_reasons() -> None:
    passing = ReproducibleResearchService().run(_request()).scorecard
    failing_request = _request()
    failing_request = replace(
        failing_request,
        hard_gates=replace(
            failing_request.hard_gates,
            sharpe=Decimal("0.50"),
        ),
    )
    failing = ReproducibleResearchService().run(failing_request).scorecard

    with pytest.raises(ManifestError, match="scorecard_failure_binding_mismatch"):
        replace(failing, failures=(), promotion_eligible=True)
    with pytest.raises(ManifestError, match="scorecard_failure_binding_mismatch"):
        replace(
            passing,
            failures=("invented_failure",),
            promotion_eligible=False,
        )


def test_holdout_reuse_and_incomplete_registry_fail_closed() -> None:
    request = _request()
    ReproducibleResearchService().run(request)
    with pytest.raises(ManifestError, match="holdout_already_revealed"):
        ReproducibleResearchService().run(request)

    incomplete = _request()
    incomplete.registry.start_attempt(
        trial_id="trial-00",
        attempt_id="extra-attempt",
        code_hash=HASH_C,
        data_hash=incomplete.dataset_manifest.dataset_id,
    )
    with pytest.raises(ManifestError, match="incomplete_trial_registry"):
        ReproducibleResearchService().run(incomplete)


def test_public_research_workflow_rejects_offline_process_local_holdout_store() -> None:
    request = replace(_request(), offline_test_only=False)

    with pytest.raises(ManifestError, match="durable_holdout_store_required"):
        ReproducibleResearchService().run(request)


@pytest.mark.parametrize("mutation", ["missing_day", "holdout_day"])
def test_return_matrix_dates_must_exactly_match_approved_pre_holdout_oos(
    mutation: str,
) -> None:
    baseline = _request()
    dates = baseline.registry.build_return_matrix().dates
    mutated = (
        dates[:-1]
        if mutation == "missing_day"
        else dates[:-1] + (baseline.plan.holdout.start,)
    )

    with pytest.raises(ManifestError, match="return_matrix_oos_dates_mismatch"):
        ReproducibleResearchService().run(_request(return_dates=mutated))
