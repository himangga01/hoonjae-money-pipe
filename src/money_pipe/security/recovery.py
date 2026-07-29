"""Deterministic evidence evaluation for fail-closed PostgreSQL restore drills."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Self

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc

AUDIT_GAP = "AUDIT_GAP"
RPO_TARGET = timedelta(minutes=5)
RTO_TARGET = timedelta(minutes=60)
_RESTORE_EVALUATION_SEAL: Final = object()


class RestoreEvidenceError(SafeDomainError):
    """A restore drill omitted or contradicted one mandatory safety control."""


@dataclass(frozen=True, slots=True)
class RestoreEvidence:
    """Secret-free measurements and integrity observations from one PITR drill."""

    base_backup_encrypted: bool
    continuous_wal_verified: bool
    pitr_retention_days: int
    failure_at: datetime
    latest_recoverable_at: datetime
    restore_started_at: datetime
    restore_completed_at: datetime
    tombstones_applied_at: datetime
    payload_access_enabled_at: datetime
    expected_audit_head: str
    restored_audit_head: str
    expected_tombstone_catalog: str
    restored_tombstone_catalog: str
    resurrected_payload_refs: tuple[str, ...]
    live_state: str
    audit_verified: bool
    gate_reconciled_read_only: bool


@dataclass(frozen=True, slots=True, init=False)
class RestoreEvaluation:
    """Measured recovery outcome that never grants live authority."""

    measured_rpo: timedelta
    measured_rto: timedelta
    rpo_target_met: bool
    rto_target_met: bool
    incident_code: str | None
    audit_gap_latched: bool
    live_state: str
    user_closure_required: bool
    evidence_hash: str
    _seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise RestoreEvidenceError("restore_evaluation_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        measured_rpo: timedelta,
        measured_rto: timedelta,
        rpo_target_met: bool,
        rto_target_met: bool,
        incident_code: str | None,
        audit_gap_latched: bool,
        live_state: str,
        user_closure_required: bool,
        evidence_hash: str,
    ) -> Self:
        evaluation = object.__new__(cls)
        for name, value in (
            ("measured_rpo", measured_rpo),
            ("measured_rto", measured_rto),
            ("rpo_target_met", rpo_target_met),
            ("rto_target_met", rto_target_met),
            ("incident_code", incident_code),
            ("audit_gap_latched", audit_gap_latched),
            ("live_state", live_state),
            ("user_closure_required", user_closure_required),
            ("evidence_hash", evidence_hash),
            ("_seal", _RESTORE_EVALUATION_SEAL),
        ):
            object.__setattr__(evaluation, name, value)
        return evaluation


def evaluate_restore(evidence: RestoreEvidence) -> RestoreEvaluation:
    """Validate mandatory controls and measure RPO/RTO without unlocking live."""
    if not isinstance(evidence, RestoreEvidence):
        raise RestoreEvidenceError("restore_evidence_required")
    if evidence.base_backup_encrypted is not True:
        raise RestoreEvidenceError("encrypted_base_backup_required")
    if evidence.continuous_wal_verified is not True:
        raise RestoreEvidenceError("continuous_wal_required")
    if (
        isinstance(evidence.pitr_retention_days, bool)
        or not isinstance(evidence.pitr_retention_days, int)
        or evidence.pitr_retention_days < 35
    ):
        raise RestoreEvidenceError("pitr_35_day_retention_required")

    failure_at = _utc(evidence.failure_at)
    recoverable_at = _utc(evidence.latest_recoverable_at)
    restore_started_at = _utc(evidence.restore_started_at)
    restore_completed_at = _utc(evidence.restore_completed_at)
    tombstones_applied_at = _utc(evidence.tombstones_applied_at)
    payload_access_enabled_at = _utc(evidence.payload_access_enabled_at)
    if recoverable_at > failure_at:
        raise RestoreEvidenceError("recoverable_time_after_failure")
    if restore_completed_at < restore_started_at:
        raise RestoreEvidenceError("restore_time_order_invalid")
    if tombstones_applied_at > payload_access_enabled_at:
        raise RestoreEvidenceError("tombstone_first_restore_required")
    if (
        not isinstance(evidence.resurrected_payload_refs, tuple)
        or any(not isinstance(item, str) or not item for item in evidence.resurrected_payload_refs)
    ):
        raise RestoreEvidenceError("canonical_resurrected_payload_refs_required")
    if evidence.resurrected_payload_refs:
        raise RestoreEvidenceError("ttl_payload_resurrection")
    if evidence.live_state != "LOCKED":
        raise RestoreEvidenceError("restore_live_lock_required")
    if evidence.audit_verified is not True:
        raise RestoreEvidenceError("restore_audit_verification_required")
    if evidence.gate_reconciled_read_only is not True:
        raise RestoreEvidenceError("restore_gate_reconciliation_required")
    for value in (
        evidence.expected_audit_head,
        evidence.restored_audit_head,
        evidence.expected_tombstone_catalog,
        evidence.restored_tombstone_catalog,
    ):
        if not is_canonical_sha256_reference(value):
            raise RestoreEvidenceError("canonical_restore_integrity_hash_required")

    audit_gap = (
        evidence.expected_audit_head != evidence.restored_audit_head
        or evidence.expected_tombstone_catalog != evidence.restored_tombstone_catalog
    )
    measured_rpo = failure_at - recoverable_at
    measured_rto = restore_completed_at - restore_started_at
    return RestoreEvaluation._mint(
        measured_rpo=measured_rpo,
        measured_rto=measured_rto,
        rpo_target_met=measured_rpo <= RPO_TARGET,
        rto_target_met=measured_rto <= RTO_TARGET,
        incident_code=AUDIT_GAP if audit_gap else None,
        audit_gap_latched=audit_gap,
        live_state="LOCKED",
        user_closure_required=True,
        evidence_hash=_restore_evidence_hash(evidence),
    )


def require_restore_evaluation(
    evaluation: object,
    *,
    evidence_hash: str,
) -> RestoreEvaluation:
    """Verify trusted evaluation provenance and exact source-content binding."""
    if (
        type(evaluation) is not RestoreEvaluation
        or getattr(evaluation, "_seal", None) is not _RESTORE_EVALUATION_SEAL
    ):
        raise RestoreEvidenceError("trusted_restore_evaluation_required")
    if (
        not is_canonical_sha256_reference(evidence_hash)
        or evaluation.evidence_hash != evidence_hash
    ):
        raise RestoreEvidenceError("restore_evidence_hash_mismatch")
    return evaluation


def _restore_evidence_hash(evidence: RestoreEvidence) -> str:
    canonical = json.dumps(
        (
            "RESTORE_EVIDENCE_V1",
            evidence.base_backup_encrypted,
            evidence.continuous_wal_verified,
            evidence.pitr_retention_days,
            evidence.failure_at.isoformat(),
            evidence.latest_recoverable_at.isoformat(),
            evidence.restore_started_at.isoformat(),
            evidence.restore_completed_at.isoformat(),
            evidence.tombstones_applied_at.isoformat(),
            evidence.payload_access_enabled_at.isoformat(),
            evidence.expected_audit_head,
            evidence.restored_audit_head,
            evidence.expected_tombstone_catalog,
            evidence.restored_tombstone_catalog,
            evidence.resurrected_payload_refs,
            evidence.live_state,
            evidence.audit_verified,
            evidence.gate_reconciled_read_only,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _utc(value: datetime) -> datetime:
    try:
        return ensure_utc(value)
    except (TypeError, ValueError):
        raise RestoreEvidenceError("utc_restore_timestamp_required") from None
