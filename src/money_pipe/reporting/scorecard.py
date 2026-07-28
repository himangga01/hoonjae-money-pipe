"""Secret-safe Korean research scorecard with content-addressed evidence."""

from dataclasses import dataclass
from decimal import Decimal

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import canonical_decimal_text
from money_pipe.research.manifest import ManifestError, canonical_hash
from money_pipe.research.score import HardGateDecision, ScoreResult
from money_pipe.research.splits import HoldoutReceipt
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
        if not isinstance(self.dsr, DsrResult) or not isinstance(self.pbo, PboResult):
            raise ManifestError("statistical_evidence_required")
        if not isinstance(self.hard_gates, HardGateDecision):
            raise ManifestError("hard_gate_decision_required")
        if not isinstance(self.holdout_receipt, HoldoutReceipt):
            raise ManifestError("holdout_receipt_required")
        if not isinstance(self.promotion_eligible, bool):
            raise ManifestError("promotion_eligibility_required")
        if self.promotion_eligible != (not self.failures):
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
            "holdout": {
                "candidate_hash": self.holdout_receipt.candidate_hash,
                "completed_trades": self.holdout_receipt.completed_trades,
                "end": _time(self.holdout_receipt.holdout.end),
                "start": _time(self.holdout_receipt.holdout.start),
                "state": self.holdout_receipt.state.value,
            },
            "matrix_hash": self.matrix_hash,
            "pbo_probability": _decimal(self.pbo.probability),
            "promotion_eligible": self.promotion_eligible,
            "registry_sequence_hash": self.registry_sequence_hash,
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


def _decimal(value: Decimal) -> str:
    return canonical_decimal_text(value)


def _time(value: object) -> str:
    return value.isoformat().replace("+00:00", "Z")  # type: ignore[union-attr]

