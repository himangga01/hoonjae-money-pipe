"""Reproducible dataset→registry→folds→holdout→scorecard assembly."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from money_pipe.research.manifest import (
    DatasetManifest,
    EvaluationManifest,
    ManifestError,
    canonical_hash,
    verify_manifest,
)
from money_pipe.research.score import (
    HardGateMetrics,
    ScoreInputs,
    evaluate_hard_gates,
    score_v1,
)
from money_pipe.research.splits import HoldoutConsumptionStore, ResearchPlan
from money_pipe.research.statistics import dsr_v1, pbo_cscv_v1
from money_pipe.research.trials import TrialRegistry
from money_pipe.reporting.scorecard import ResearchScorecard


@dataclass(frozen=True, slots=True)
class ResearchRunRequest:
    """All immutable inputs and one-time state required by a research run."""

    dataset_manifest: DatasetManifest
    expected_dataset_id: str
    evaluation_manifest: EvaluationManifest
    plan: ResearchPlan
    holdout_store: HoldoutConsumptionStore
    offline_test_only: bool
    registry: TrialRegistry
    candidate_trial_id: str
    holdout_completed_trades: int
    score_inputs: ScoreInputs
    hard_gates: HardGateMetrics
    event_records: tuple[object, ...]
    trade_records: tuple[object, ...]
    daily_return_records: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class ResearchRunResult:
    """Stable artifact hashes and safe scorecard from one complete evaluation."""

    run_hash: str
    event_hash: str
    trade_hash: str
    daily_return_hash: str
    scorecard: ResearchScorecard


class ReproducibleResearchService:
    """Fail closed on provenance, registry, fold, or holdout inconsistencies."""

    def run(self, request: ResearchRunRequest) -> ResearchRunResult:
        if not isinstance(request, ResearchRunRequest):
            raise ManifestError("research_run_request_required")
        dataset_id = verify_manifest(
            request.dataset_manifest,
            request.expected_dataset_id,
        )
        evaluation = request.evaluation_manifest
        if evaluation.dataset_id != dataset_id:
            raise ManifestError("evaluation_dataset_mismatch")
        if evaluation.strategy_hash != request.registry.code_hash:
            raise ManifestError("evaluation_strategy_registry_mismatch")
        if request.registry.data_hash != dataset_id:
            raise ManifestError("registry_dataset_mismatch")
        if evaluation.risk_policy_version != request.score_inputs.risk_policy_version:
            raise ManifestError("score_risk_policy_mismatch")
        if (
            getattr(request.holdout_store, "durable", None) is not True
            and request.offline_test_only is not True
        ):
            raise ManifestError("durable_holdout_store_required")
        self._verify_plan(request.plan, evaluation)
        matrix = request.registry.build_return_matrix()
        if matrix.dates != self._approved_oos_dates(evaluation):
            raise ManifestError("return_matrix_oos_dates_mismatch")
        try:
            candidate_column = matrix.trial_ids.index(request.candidate_trial_id)
        except ValueError:
            raise ManifestError("candidate_trial_not_in_matrix") from None
        candidate_returns = tuple(row[candidate_column] for row in matrix.rows)
        dsr = dsr_v1(candidate_returns, matrix.rows)
        pbo = pbo_cscv_v1(matrix.rows, trial_ids=matrix.trial_ids)
        receipt = request.holdout_store.consume_once(
            evaluation_id=evaluation.evaluation_id,
            dataset_id=dataset_id,
            holdout=evaluation.holdout,
            candidate_hash=evaluation.strategy_hash,
            risk_policy_hash=evaluation.risk_policy_hash,
            completed_trades=request.holdout_completed_trades,
            minimum_trades=request.plan.protocol.holdout_minimum_trades,
        )
        authoritative_gates = replace(
            request.hard_gates,
            dsr_probability=dsr.probability,
            pbo_probability=pbo.probability,
            holdout_completed_trades=request.holdout_completed_trades,
        )
        gates = evaluate_hard_gates(authoritative_gates)
        score = score_v1(request.score_inputs)
        failures = list(gates.failures)
        if request.score_inputs.positive_walk_forward_ratio is None:
            failures.append("positive_walk_forward_ratio_undefined")
        elif request.score_inputs.positive_walk_forward_ratio < 0.70:
            failures.append("positive_walk_forward_ratio_below_minimum")
        if score.total < 70:
            failures.append("score_v1_below_testnet_minimum")
        event_hash = canonical_hash(list(request.event_records))
        trade_hash = canonical_hash(list(request.trade_records))
        daily_return_hash = canonical_hash(list(request.daily_return_records))
        scorecard = ResearchScorecard(
            dataset_id=dataset_id,
            evaluation_id=evaluation.evaluation_id,
            registry_sequence_hash=request.registry.sequence_hash,
            matrix_hash=matrix.matrix_hash,
            event_hash=event_hash,
            trade_hash=trade_hash,
            daily_return_hash=daily_return_hash,
            score_inputs=request.score_inputs,
            hard_gate_metrics=authoritative_gates,
            score=score,
            dsr=dsr,
            pbo=pbo,
            hard_gates=gates,
            holdout_receipt=receipt,
            promotion_eligible=not failures,
            failures=tuple(dict.fromkeys(failures)),
        )
        run_hash = canonical_hash(
            {
                "daily_return_hash": daily_return_hash,
                "dataset_id": dataset_id,
                "evaluation_id": evaluation.evaluation_id,
                "event_hash": event_hash,
                "matrix_hash": matrix.matrix_hash,
                "registry_sequence_hash": request.registry.sequence_hash,
                "scorecard_hash": scorecard.scorecard_hash,
                "trade_hash": trade_hash,
                "version": "RESEARCH_RUN_V1",
            }
        )
        return ResearchRunResult(
            run_hash=run_hash,
            event_hash=event_hash,
            trade_hash=trade_hash,
            daily_return_hash=daily_return_hash,
            scorecard=scorecard,
        )

    @staticmethod
    def _verify_plan(plan: ResearchPlan, evaluation: EvaluationManifest) -> None:
        if not isinstance(plan, ResearchPlan):
            raise ManifestError("research_plan_required")
        if evaluation.oos_segments != tuple(fold.oos for fold in plan.folds):
            raise ManifestError("evaluation_fold_boundaries_mismatch")
        if evaluation.holdout != plan.holdout:
            raise ManifestError("evaluation_holdout_mismatch")
        if any(
            fold.purge_days != evaluation.purge_days
            or fold.embargo_days != evaluation.embargo_days
            for fold in plan.folds
        ):
            raise ManifestError("evaluation_purge_embargo_mismatch")

    @staticmethod
    def _approved_oos_dates(
        evaluation: EvaluationManifest,
    ) -> tuple[datetime, ...]:
        dates: list[datetime] = []
        for segment in evaluation.oos_segments:
            current = segment.start
            while current < segment.end:
                if current >= evaluation.holdout.start:
                    raise ManifestError("return_matrix_oos_dates_mismatch")
                dates.append(current)
                current += timedelta(days=1)
        return tuple(dates)
