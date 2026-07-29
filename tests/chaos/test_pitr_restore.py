"""Deterministic PITR and fail-closed restore-drill contracts."""
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from money_pipe.security.recovery import (
    AUDIT_GAP,
    RestoreEvidence,
    RestoreEvidenceAuthorityPair,
    RestoreEvidenceError,
    create_restore_evidence_authority_pair,
    evaluate_restore,
    require_restore_evaluation,
)

ROOT = Path(__file__).resolve().parents[2]
HASH_A = "sha256:" + ("a" * 64)
HASH_B = "sha256:" + ("b" * 64)
START = datetime(2026, 7, 29, 0, 0, tzinfo=UTC)
RESTORE_AUTHORITY = create_restore_evidence_authority_pair()


def _evidence(
    *,
    authority: RestoreEvidenceAuthorityPair = RESTORE_AUTHORITY,
    **overrides: object,
) -> RestoreEvidence:
    values: dict[str, object] = {
        "base_backup_encrypted": True,
        "continuous_wal_verified": True,
        "pitr_retention_days": 35,
        "failure_at": START + timedelta(minutes=30),
        "latest_recoverable_at": START + timedelta(minutes=28),
        "restore_started_at": START + timedelta(minutes=31),
        "restore_completed_at": START + timedelta(minutes=56),
        "tombstones_applied_at": START + timedelta(minutes=45),
        "payload_access_enabled_at": START + timedelta(minutes=46),
        "expected_audit_head": HASH_A,
        "restored_audit_head": HASH_A,
        "expected_tombstone_catalog": HASH_B,
        "restored_tombstone_catalog": HASH_B,
        "resurrected_payload_refs": (),
        "live_state": "LOCKED",
        "audit_verified": True,
        "gate_reconciled_read_only": True,
    }
    values.update(overrides)
    return authority.issuer.issue(
        **values,  # type: ignore[arg-type]
    )


def _evaluate(evidence: RestoreEvidence):
    return evaluate_restore(
        evidence,
        verifier=RESTORE_AUTHORITY.verifier,
    )


@pytest.mark.chaos
def test_valid_restore_measures_targets_but_remains_live_locked() -> None:
    result = _evaluate(_evidence())

    assert result.measured_rpo == timedelta(minutes=2)
    assert result.measured_rto == timedelta(minutes=25)
    assert result.rpo_target_met is True
    assert result.rto_target_met is True
    assert result.audit_gap_latched is False
    assert result.live_state == "LOCKED"
    assert result.user_closure_required is True


@pytest.mark.chaos
def test_anchor_or_tombstone_mismatch_permanently_latches_audit_gap() -> None:
    for mutation in (
        {"restored_audit_head": HASH_B},
        {"restored_tombstone_catalog": HASH_A},
    ):
        result = _evaluate(_evidence(**mutation))

        assert result.incident_code == AUDIT_GAP
        assert result.audit_gap_latched is True
        assert result.live_state == "LOCKED"
        assert result.user_closure_required is True


@pytest.mark.chaos
@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ({"base_backup_encrypted": False}, "encrypted_base_backup_required"),
        ({"continuous_wal_verified": False}, "continuous_wal_required"),
        ({"pitr_retention_days": 34}, "pitr_35_day_retention_required"),
        (
            {"tombstones_applied_at": START + timedelta(minutes=47)},
            "tombstone_first_restore_required",
        ),
        ({"resurrected_payload_refs": ("payload-expired",)}, "ttl_payload_resurrection"),
        ({"live_state": "UNLOCKED"}, "restore_live_lock_required"),
        ({"audit_verified": False}, "restore_audit_verification_required"),
        ({"gate_reconciled_read_only": False}, "restore_gate_reconciliation_required"),
    ],
)
def test_restore_fails_closed_on_missing_recovery_control(
    mutation: dict[str, object],
    code: str,
) -> None:
    with pytest.raises(RestoreEvidenceError, match=code):
        _evaluate(_evidence(**mutation))


@pytest.mark.chaos
def test_slow_drill_is_measured_without_claiming_the_target_passed() -> None:
    evidence = _evidence(
        latest_recoverable_at=START + timedelta(minutes=20),
        restore_completed_at=START + timedelta(hours=2),
    )

    result = _evaluate(evidence)

    assert result.rpo_target_met is False
    assert result.rto_target_met is False
    assert result.live_state == "LOCKED"


@pytest.mark.chaos
def test_foreign_restore_receipts_cannot_cross_the_trusted_verifier() -> None:
    foreign = create_restore_evidence_authority_pair()
    foreign_evidence = _evidence(authority=foreign)

    with pytest.raises(
        RestoreEvidenceError,
        match="trusted_restore_evidence_required",
    ):
        evaluate_restore(
            foreign_evidence,
            verifier=RESTORE_AUTHORITY.verifier,
        )

    foreign_evaluation = evaluate_restore(
        foreign_evidence,
        verifier=foreign.verifier,
    )
    with pytest.raises(
        RestoreEvidenceError,
        match="trusted_restore_evaluation_required",
    ):
        require_restore_evaluation(
            foreign_evaluation,
            evidence_hash=foreign_evidence.evidence_hash,
            verifier=RESTORE_AUTHORITY.verifier,
        )


@pytest.mark.chaos
def test_malformed_restore_receipt_fails_closed_at_hash_revalidation() -> None:
    evidence = _evidence()
    object.__setattr__(evidence, "failure_at", "not-a-timestamp")

    with pytest.raises(
        RestoreEvidenceError,
        match="trusted_restore_evidence_required",
    ):
        evaluate_restore(
            evidence,
            verifier=RESTORE_AUTHORITY.verifier,
        )


@pytest.mark.chaos
def test_backup_restore_scripts_encode_encryption_wal_and_safe_ordering() -> None:
    backup = (ROOT / "deploy/postgres/backup.sh").read_text(encoding="utf-8")
    restore = (ROOT / "deploy/postgres/restore.sh").read_text(encoding="utf-8")
    verify = (ROOT / "deploy/postgres/verify-restore.sh").read_text(encoding="utf-8")
    archive_wal = (ROOT / "deploy/postgres/archive-wal.sh").read_text(encoding="utf-8")
    restore_wal = (ROOT / "deploy/postgres/restore-wal.sh").read_text(encoding="utf-8")
    config = (ROOT / "deploy/postgres/postgresql.conf").read_text(encoding="utf-8")

    for script in (backup, restore, verify, archive_wal, restore_wal):
        assert "set -eu" in script
        assert "set -x" not in script
        assert "|| true" not in script

    assert "pg_basebackup" in backup
    assert "--wal-method=fetch" in backup
    assert "--pgdata=-" in backup
    assert "--format=tar" in backup
    assert "mkfifo" in backup
    assert "openssl enc -aes-256-cbc -pbkdf2" in backup
    assert "--format=plain" not in backup
    assert "plain_dir" not in backup
    assert "plain_archive" not in backup
    assert "PITR_RETENTION_DAYS:=35" in backup
    assert "archive_mode = on" in config
    assert "archive_timeout = 300s" in config
    assert "restore_command" in config
    assert "sha256sum -c" in restore
    assert "recovery_target_time" in restore
    assert "recovery.signal" in restore
    assert "money-pipe recovery" not in restore
    assert "money-pipe recovery" not in verify
    assert "WAL_ARCHIVE_ROOT" in archive_wal
    assert "sha256sum -c" in restore_wal

    lock = restore.index("LIVE_LOCKED")
    checksum = restore.index("sha256sum -c")
    recovery_signal = restore.index("recovery.signal")
    assert lock < checksum < recovery_signal
    assert "AUDIT_GAP" in verify
