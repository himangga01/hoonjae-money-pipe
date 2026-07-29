"""Secret-safe Korean research scorecard with content-addressed evidence."""

from dataclasses import dataclass
from decimal import Decimal

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import canonical_decimal_text
from money_pipe.research.manifest import ManifestError, canonical_hash
from money_pipe.research.score import (
    HardGateDecision,
    HardGateMetrics,
    ScoreInputs,
    ScoreResult,
    evaluate_hard_gates,
    score_v1,
)
from money_pipe.research.splits import HoldoutReceipt, verify_holdout_receipt
from money_pipe.research.statistics import DsrResult, PboResult


@dataclass(frozen=True, slots=True)
class ResearchScorecard:
    """Only allowlisted research evidence; raw payloads and credentials cannot enter."""

    dataset_id: str
    evaluation_id: str
    registry_sequence_hash: str
    matrix_hash: str
    event_hash: str
    trade_hash: str
    daily_return_hash: str
    score_inputs: ScoreInputs
    hard_gate_metrics: HardGateMetrics
    score: ScoreResult
    dsr: DsrResult
    pbo: PboResult
    hard_gates: HardGateDecision
    holdout_receipt: HoldoutReceipt
    promotion_eligible: bool
    failures: tuple[str, ...]
    version: str = "RESEARCH_SCORECARD_V1"

    def __post_init__(self) -> None:
        for value in (
            self.dataset_id,
            self.evaluation_id,
            self.registry_sequence_hash,
            self.matrix_hash,
            self.event_hash,
            self.trade_hash,
            self.daily_return_hash,
        ):
            if not is_canonical_sha256_reference(value):
                raise ManifestError("canonical_sha256_reference_required")
        if not isinstance(self.score, ScoreResult):
            raise ManifestError("score_result_required")
        if not isinstance(self.score_inputs, ScoreInputs):
            raise ManifestError("score_inputs_required")
        if not isinstance(self.hard_gate_metrics, HardGateMetrics):
            raise ManifestError("hard_gate_metrics_required")
        if score_v1(self.score_inputs) != self.score:
            raise ManifestError("score_input_result_mismatch")
        if not isinstance(self.dsr, DsrResult) or not isinstance(self.pbo, PboResult):
            raise ManifestError("statistical_evidence_required")
        if not isinstance(self.hard_gates, HardGateDecision):
            raise ManifestError("hard_gate_decision_required")
        if (
            evaluate_hard_gates(self.hard_gate_metrics) != self.hard_gates
            or self.hard_gate_metrics.dsr_probability != self.dsr.probability
            or self.hard_gate_metrics.pbo_probability != self.pbo.probability
        ):
            raise ManifestError("hard_gate_input_result_mismatch")
        if not isinstance(self.holdout_receipt, HoldoutReceipt):
            raise ManifestError("holdout_receipt_required")
        verify_holdout_receipt(self.holdout_receipt)
        if (
            self.holdout_receipt.dataset_id != self.dataset_id
            or self.holdout_receipt.evaluation_id != self.evaluation_id
            or not is_canonical_sha256_reference(
                self.holdout_receipt.receipt_hash or ""
            )
        ):
            raise ManifestError("canonical_holdout_receipt_required")
        if (
            self.holdout_receipt.completed_trades
            != self.hard_gate_metrics.holdout_completed_trades
        ):
            raise ManifestError("holdout_hard_gate_binding_mismatch")
        expected_failures = derive_research_scorecard_failures(
            self.score_inputs,
            self.score,
            self.hard_gates,
        )
        if self.failures != expected_failures:
            raise ManifestError("scorecard_failure_binding_mismatch")
        if not isinstance(self.promotion_eligible, bool):
            raise ManifestError("promotion_eligibility_required")
        if self.promotion_eligible != (not expected_failures):
            raise ManifestError("scorecard_eligibility_failure_mismatch")
        if self.version != "RESEARCH_SCORECARD_V1":
            raise ManifestError("research_scorecard_version_required")

    @property
    def scorecard_hash(self) -> str:
        return canonical_hash(self.payload())

    def payload(self) -> dict[str, object]:
        components = self.score.components
        return {
            "daily_return_hash": self.daily_return_hash,
            "dataset_id": self.dataset_id,
            "dsr_probability": _decimal(self.dsr.probability),
            "evaluation_id": self.evaluation_id,
            "event_hash": self.event_hash,
            "failures": list(self.failures),
            "hard_gate_failures": list(self.hard_gates.failures),
            "hard_gate_metrics": _hard_gate_metrics_payload(
                self.hard_gate_metrics
            ),
            "holdout": {
                "candidate_hash": self.holdout_receipt.candidate_hash,
                "completed_trades": self.holdout_receipt.completed_trades,
                "dataset_id": self.holdout_receipt.dataset_id,
                "end": _time(self.holdout_receipt.holdout.end),
                "evaluation_id": self.holdout_receipt.evaluation_id,
                "minimum_trades": self.holdout_receipt.minimum_trades,
                "receipt_hash": self.holdout_receipt.receipt_hash,
                "risk_policy_hash": self.holdout_receipt.risk_policy_hash,
                "source_type": self.holdout_receipt.source_type,
                "start": _time(self.holdout_receipt.holdout.start),
                "state": self.holdout_receipt.state.value,
            },
            "matrix_hash": self.matrix_hash,
            "pbo_probability": _decimal(self.pbo.probability),
            "promotion_eligible": self.promotion_eligible,
            "registry_sequence_hash": self.registry_sequence_hash,
            "score_inputs": _score_inputs_payload(self.score_inputs),
            "score": {
                "components": {
                    "cost_resilience": _decimal(components.cost_resilience),
                    "execution_realism": _decimal(components.execution_realism),
                    "profitability": _decimal(components.profitability),
                    "risk": _decimal(components.risk),
                    "simplicity": _decimal(components.simplicity),
                    "stability": _decimal(components.stability),
                },
                "risk_policy_version": self.score.risk_policy_version,
                "total": _decimal(self.score.total),
                "undefined_components": list(self.score.undefined_components),
                "version": self.score.version,
            },
            "trade_hash": self.trade_hash,
            "version": self.version,
        }


def render_research_scorecard(scorecard: ResearchScorecard) -> str:
    """Render a fixed-order Korean report containing hashes, metrics, and reasons only."""
    if not isinstance(scorecard, ResearchScorecard):
        raise ManifestError("research_scorecard_required")
    failures = "없음" if not scorecard.failures else ",".join(scorecard.failures)
    status = "승격 후보" if scorecard.promotion_eligible else "승격 실패"
    return "\n".join(
        (
            "[연구 점수표]",
            f"상태: {status}",
            f"dataset={scorecard.dataset_id}",
            f"evaluation={scorecard.evaluation_id}",
            f"registry={scorecard.registry_sequence_hash}",
            f"matrix={scorecard.matrix_hash}",
            f"events={scorecard.event_hash}",
            f"trades={scorecard.trade_hash}",
            f"daily_returns={scorecard.daily_return_hash}",
            f"SCORE_V1={_decimal(scorecard.score.total)}",
            f"DSR_V1={_decimal(scorecard.dsr.probability)}",
            f"PBO_CSCV_V1={_decimal(scorecard.pbo.probability)}",
            f"holdout_trades={scorecard.holdout_receipt.completed_trades}",
            f"실패 사유: {failures}",
            f"scorecard={scorecard.scorecard_hash}",
            "실거래 잠금: 유지",
        )
    )


def derive_research_scorecard_failures(
    score_inputs: ScoreInputs,
    score: ScoreResult,
    hard_gates: HardGateDecision,
) -> tuple[str, ...]:
    """Derive the only permitted failure set from the content-bound inputs."""
    failures = list(hard_gates.failures)
    if score_inputs.positive_walk_forward_ratio is None:
        failures.append("positive_walk_forward_ratio_undefined")
    elif score_inputs.positive_walk_forward_ratio < Decimal("0.70"):
        failures.append("positive_walk_forward_ratio_below_minimum")
    if score.total < Decimal("70"):
        failures.append("score_v1_below_testnet_minimum")
    return tuple(dict.fromkeys(failures))


def _decimal(value: Decimal) -> str:
    return canonical_decimal_text(value)


def _time(value: object) -> str:
    return value.isoformat().replace("+00:00", "Z")  # type: ignore[union-attr]


def _optional_decimal(value: Decimal | None) -> str | None:
    return None if value is None else _decimal(value)


def _score_inputs_payload(inputs: ScoreInputs) -> dict[str, object]:
    return {
        "base_net_return": _optional_decimal(inputs.base_net_return),
        "cagr": _optional_decimal(inputs.cagr),
        "calmar": _optional_decimal(inputs.calmar),
        "completed_trades": inputs.completed_trades,
        "free_parameter_count": inputs.free_parameter_count,
        "largest_positive_segment_share": _optional_decimal(
            inputs.largest_positive_segment_share
        ),
        "max_drawdown": _optional_decimal(inputs.max_drawdown),
        "positive_walk_forward_ratio": _optional_decimal(
            inputs.positive_walk_forward_ratio
        ),
        "profit_factor": _optional_decimal(inputs.profit_factor),
        "required_stress_returns": [
            [name.value, _decimal(value)]
            for name, value in inputs.required_stress_returns
        ],
        "risk_policy_version": inputs.risk_policy_version,
        "unfillable_order_ratio": _optional_decimal(
            inputs.unfillable_order_ratio
        ),
    }


def _hard_gate_metrics_payload(metrics: HardGateMetrics) -> dict[str, object]:
    return {
        "adl_count": metrics.adl_count,
        "base_and_stress_returns": [
            [name.value, _decimal(value)]
            for name, value in metrics.base_and_stress_returns
        ],
        "dsr_probability": _optional_decimal(metrics.dsr_probability),
        "holdout_completed_trades": metrics.holdout_completed_trades,
        "liquidation_count": metrics.liquidation_count,
        "max_drawdown": _optional_decimal(metrics.max_drawdown),
        "pbo_probability": _optional_decimal(metrics.pbo_probability),
        "profit_factor": _optional_decimal(metrics.profit_factor),
        "sharpe": _optional_decimal(metrics.sharpe),
    }
