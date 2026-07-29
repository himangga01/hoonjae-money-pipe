"""Trusted-issuer boundaries for Telegram, promotion, and WORM receipts."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.audit.anchor import (
    AnchorAction,
    AnchorCoordinator,
    AnchorPermit,
    InMemoryWormPort,
    WormAnchorError,
)
from money_pipe.audit.chain import AuditChain, TombstoneCatalog
from money_pipe.control.telegram.commands import CommandError, ControlStepUpEvidence
from money_pipe.control.telegram.models import (
    AuthorizedTelegramUpdate,
    TelegramUpdateKind,
)
from money_pipe.promotion.live_activation import LiveActivationPersistenceReceipt
from money_pipe.promotion.protection_evidence import (
    ProtectionEligibility,
    ProtectionEvidenceDecision,
    ProtectionEvidenceError,
)
from money_pipe.promotion.step_up import (
    StepUpAuthorization,
    StepUpError,
    StepUpOperation,
)
from money_pipe.security.recovery import (
    RestoreEvidence,
    RestoreEvidenceError,
    RestoreEvaluation,
)

NOW = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)
HASH = "sha256:" + "a" * 64


def test_authorized_update_requires_the_authenticator_issuer() -> None:
    with pytest.raises(TypeError, match="authorized_telegram_factory_required"):
        AuthorizedTelegramUpdate(
            update_id=1,
            kind=TelegramUpdateKind.MESSAGE,
            principal_ref=HASH,
            chat_ref=HASH,
            received_at=NOW,
            text="/stop",
        )


def test_control_step_up_receipt_requires_a_trusted_issuer() -> None:
    with pytest.raises(CommandError, match="control_step_up_factory_required"):
        ControlStepUpEvidence(
            challenge_ref=HASH,
            incident_epoch=1,
            audit_head=HASH,
            event_watermark=HASH,
            verified_at=NOW,
        )


def test_anchor_permit_cannot_cross_coordinator_issuer() -> None:
    first = AnchorCoordinator(
        chain=AuditChain(),
        tombstones=TombstoneCatalog(),
        worm=InMemoryWormPort(),
    )
    second = AnchorCoordinator(
        chain=AuditChain(),
        tombstones=TombstoneCatalog(),
        worm=InMemoryWormPort(),
    )
    permit = first.confirm_before(
        AnchorAction.LIVE_EXTERNAL_CHANGE,
        confirmed_at=NOW,
    )

    with pytest.raises(WormAnchorError, match="anchor_permit_issuer_mismatch"):
        second.require_current(permit, AnchorAction.LIVE_EXTERNAL_CHANGE)


def test_anchor_permit_cannot_be_caller_constructed() -> None:
    with pytest.raises(WormAnchorError, match="anchor_permit_factory_required"):
        AnchorPermit(
            action=AnchorAction.LIVE_EXTERNAL_CHANGE,
            audit_head=HASH,
            tombstone_catalog_hash=HASH,
            confirmation_ref=HASH,
        )


def test_restore_evaluation_cannot_be_caller_constructed() -> None:
    with pytest.raises(RestoreEvidenceError, match="restore_evaluation_factory_required"):
        RestoreEvaluation(
            measured_rpo=timedelta(0),
            measured_rto=timedelta(0),
            rpo_target_met=True,
            rto_target_met=True,
            incident_code=None,
            audit_gap_latched=False,
            live_state="LOCKED",
            user_closure_required=True,
        )


def test_restore_source_evidence_cannot_be_caller_constructed() -> None:
    with pytest.raises(
        RestoreEvidenceError,
        match="restore_evidence_factory_required",
    ):
        RestoreEvidence(
            base_backup_encrypted=True,
            continuous_wal_verified=True,
            pitr_retention_days=35,
            failure_at=NOW,
            latest_recoverable_at=NOW,
            restore_started_at=NOW,
            restore_completed_at=NOW,
            tombstones_applied_at=NOW,
            payload_access_enabled_at=NOW,
            expected_audit_head=HASH,
            restored_audit_head=HASH,
            expected_tombstone_catalog=HASH,
            restored_tombstone_catalog=HASH,
            resurrected_payload_refs=(),
            live_state="LOCKED",
            audit_verified=True,
            gate_reconciled_read_only=True,
        )


def test_protection_decision_cannot_be_caller_constructed() -> None:
    with pytest.raises(
        ProtectionEvidenceError,
        match="protection_evidence_factory_required",
    ):
        ProtectionEvidenceDecision(
            eligibility=ProtectionEligibility.LIVE_EVIDENCE_ELIGIBLE,
            reason_code=None,
            attestation_hash=HASH,
        )


def test_step_up_authorization_cannot_be_caller_constructed() -> None:
    with pytest.raises(StepUpError, match="step_up_authorization_factory_required"):
        StepUpAuthorization(
            challenge_hash=HASH,
            operation=StepUpOperation.LIVE_UNLOCK,
            target_hash=HASH,
            verified_at=NOW,
        )


def test_live_activation_receipt_cannot_be_caller_constructed() -> None:
    with pytest.raises(
        PermissionError,
        match="live_activation_receipt_factory_required",
    ):
        LiveActivationPersistenceReceipt(
            candidate_hash=HASH,
            authorization_challenge_hash=HASH,
            prior_candidate_hash=None,
        )
