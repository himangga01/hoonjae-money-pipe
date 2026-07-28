"""Deterministic automated and manual promotion evidence gates."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from money_pipe.promotion.evidence import (
    AutomatedPromotionEvidence,
    EvidenceHashes,
    ManualPromotionEvidence,
    content_hash,
)


class PromotionStage(StrEnum):
    """Promotion states produced by evidence evaluation."""

    REJECTED = "REJECTED"
    TESTNET_CANDIDATE = "TESTNET_CANDIDATE"
    TESTNET_ACTIVE = "TESTNET_ACTIVE"
    BOUNDED_LIVE_CANDIDATE = "BOUNDED_LIVE_CANDIDATE"
    DEMOTED = "DEMOTED"


@dataclass(frozen=True, slots=True)
class GateDecision:
    """Content-addressed decision retaining all evidence authority references."""

    eligible: bool
    stage: PromotionStage
    decision_type: str
    missing_evidence: tuple[str, ...]
    evidence_hash: str
    retained_hashes: EvidenceHashes
    execution_attestation_id: str | None
    live_epoch: int | None
    risk_policy_epoch: int | None
    approval_event_hash: str | None
    bounded_exposure_usdt: Decimal | None
    decision_hash: str


@dataclass(frozen=True, slots=True)
class ExistingCandidateValidation:
    valid: bool
    reason: str | None


def _decision(
    *,
    eligible: bool,
    stage: PromotionStage,
    decision_type: str,
    missing: list[str],
    evidence_hash: str,
    hashes: EvidenceHashes,
    execution_attestation_id: str | None,
    live_epoch: int | None,
    risk_policy_epoch: int | None,
    approval_event_hash: str | None,
    bounded_exposure_usdt: Decimal | None,
) -> GateDecision:
    decision_material = (
        eligible,
        stage,
        decision_type,
        tuple(missing),
        evidence_hash,
        hashes,
        execution_attestation_id,
        live_epoch,
        risk_policy_epoch,
        approval_event_hash,
        bounded_exposure_usdt,
    )
    return GateDecision(
        eligible=eligible,
        stage=stage if eligible else PromotionStage.REJECTED,
        decision_type=decision_type,
        missing_evidence=tuple(missing),
        evidence_hash=evidence_hash,
        retained_hashes=hashes,
        execution_attestation_id=execution_attestation_id,
        live_epoch=live_epoch,
        risk_policy_epoch=risk_policy_epoch,
        approval_event_hash=approval_event_hash,
        bounded_exposure_usdt=bounded_exposure_usdt,
        decision_hash=content_hash(decision_material),
    )


class AutomatedPromotionGate:
    """Apply VR-006..VR-011 and VR-013 without importing research types."""

    def evaluate(
        self,
        evidence: AutomatedPromotionEvidence,
        *,
        target: PromotionStage,
    ) -> GateDecision:
        if target not in (
            PromotionStage.TESTNET_CANDIDATE,
            PromotionStage.BOUNDED_LIVE_CANDIDATE,
        ):
            raise ValueError("unsupported_promotion_target")
        missing = self._research_missing(evidence)
        minimum_score = (
            Decimal("80")
            if target is PromotionStage.BOUNDED_LIVE_CANDIDATE
            else Decimal("70")
        )
        if not Decimal("0") <= evidence.frozen_score <= Decimal("100"):
            missing.append("frozen_score_out_of_range")
        if evidence.frozen_score < minimum_score:
            missing.append(
                "frozen_score_below_80"
                if target is PromotionStage.BOUNDED_LIVE_CANDIDATE
                else "frozen_score_below_70"
            )
        if target is PromotionStage.BOUNDED_LIVE_CANDIDATE:
            missing.extend(self._live_candidate_missing(evidence))

        testnet = evidence.testnet
        approval = evidence.approval
        return _decision(
            eligible=not missing,
            stage=target,
            decision_type="AUTOMATED_STRATEGY",
            missing=missing,
            evidence_hash=evidence.content_hash,
            hashes=evidence.hashes,
            execution_attestation_id=(
                testnet.execution_attestation_id if testnet is not None else None
            ),
            live_epoch=testnet.live_epoch if testnet is not None else None,
            risk_policy_epoch=(
                testnet.risk_policy_epoch if testnet is not None else None
            ),
            approval_event_hash=(
                approval.approval_event_hash if approval is not None else None
            ),
            bounded_exposure_usdt=evidence.bounded_exposure_usdt,
        )

    @staticmethod
    def validate_existing(
        decision: GateDecision,
        current: AutomatedPromotionEvidence,
    ) -> ExistingCandidateValidation:
        if decision.evidence_hash != current.content_hash:
            return ExistingCandidateValidation(False, "promotion_evidence_changed")
        return ExistingCandidateValidation(True, None)

    @staticmethod
    def _research_missing(evidence: AutomatedPromotionEvidence) -> list[str]:
        missing: list[str] = []
        if evidence.total_folds < 8:
            missing.append("walk_forward_folds_below_8")
        if evidence.positive_folds > evidence.total_folds:
            missing.append("positive_fold_count_invalid")
        if evidence.total_folds == 0 or (
            Decimal(evidence.positive_folds) / Decimal(evidence.total_folds)
            < Decimal("0.70")
        ):
            missing.append("positive_fold_ratio_below_70_percent")
        if evidence.dsr_probability < Decimal("0.95"):
            missing.append("dsr_below_0_95")
        if not Decimal("0") <= evidence.dsr_probability <= Decimal("1"):
            missing.append("dsr_probability_out_of_range")
        if evidence.pbo > Decimal("0.20"):
            missing.append("pbo_above_0_20")
        if not Decimal("0") <= evidence.pbo <= Decimal("1"):
            missing.append("pbo_out_of_range")
        holdout = evidence.holdout
        if holdout.calendar_days < 365:
            missing.append("holdout_days_below_365")
        if holdout.completed_trades < 30:
            missing.append("holdout_trades_below_30")
        if holdout.base_net_return <= 0:
            missing.append("holdout_base_return_not_positive")
        if not holdout.stress_net_returns or any(
            result <= 0 for result in holdout.stress_net_returns
        ):
            missing.append("holdout_stress_return_not_positive")
        if len(holdout.stress_net_returns) != 4:
            missing.append("holdout_stress_scenarios_incomplete")
        if holdout.profit_factor < Decimal("1.20"):
            missing.append("holdout_profit_factor_below_1_20")
        if holdout.sharpe < Decimal("1.00"):
            missing.append("holdout_sharpe_below_1_00")
        if holdout.max_drawdown > Decimal("0.20"):
            missing.append("holdout_mdd_above_0_20")
        if holdout.max_drawdown < 0:
            missing.append("holdout_mdd_out_of_range")
        if holdout.liquidation_count or holdout.adl_count:
            missing.append("holdout_liquidation_or_adl")
        registry = evidence.registry
        if not registry.preregistered:
            missing.append("registry_preregistration_missing")
        if not registry.all_attempts_complete:
            missing.append("registry_attempts_incomplete")
        if not registry.sequence_matches:
            missing.append("registry_sequence_mismatch")
        if not registry.code_and_data_match:
            missing.append("registry_code_or_data_mismatch")
        if not registry.matrix_hash_matches:
            missing.append("registry_matrix_hash_mismatch")
        return missing

    @staticmethod
    def _live_candidate_missing(evidence: AutomatedPromotionEvidence) -> list[str]:
        missing: list[str] = []
        testnet = evidence.testnet
        if testnet is None:
            missing.append("testnet_evidence_required")
        else:
            if testnet.calendar_days < 30:
                missing.append("testnet_days_below_30")
            if testnet.completed_count < 30:
                missing.append("testnet_completed_below_30")
            if testnet.net_return <= 0:
                missing.append("testnet_net_return_not_positive")
            if testnet.safety.total:
                missing.append("testnet_safety_incident")
        if (
            evidence.bounded_exposure_usdt is None
            or evidence.bounded_exposure_usdt <= 0
        ):
            missing.append("bounded_exposure_required")
        if evidence.approval is None:
            missing.append("approval_event_required")
        return missing


class ManualPromotionGate:
    """Apply only the distinct VR-007/VR-012 manual execution-safety gate."""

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

    def evaluate(self, evidence: ManualPromotionEvidence) -> GateDecision:
        missing: list[str] = []
        testnet = evidence.testnet
        if testnet.calendar_days < 30:
            missing.append("manual_testnet_days_below_30")
        if testnet.completed_count < 30:
            missing.append("manual_testnet_intents_below_30")
        if testnet.safety.total:
            missing.append("manual_testnet_safety_incident")
        for scenario in sorted(self.REQUIRED_SCENARIOS - testnet.scenarios):
            missing.append(f"manual_scenario_missing:{scenario}")
        if evidence.approval is None:
            missing.append("approval_event_required")
        approval_hash = (
            evidence.approval.approval_event_hash
            if evidence.approval is not None
            else None
        )
        return _decision(
            eligible=not missing,
            stage=PromotionStage.BOUNDED_LIVE_CANDIDATE,
            decision_type="MANUAL_LIVE_ENGINE",
            missing=missing,
            evidence_hash=evidence.content_hash,
            hashes=evidence.hashes,
            execution_attestation_id=testnet.execution_attestation_id,
            live_epoch=testnet.live_epoch,
            risk_policy_epoch=testnet.risk_policy_epoch,
            approval_event_hash=approval_hash,
            bounded_exposure_usdt=None,
        )
