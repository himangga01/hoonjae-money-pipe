"""Telegram 조회·제어 명령과 일회용 preview/TOTP 결속 계약."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.control.telegram.commands import (
    CommandChallengeBook,
    CommandClass,
    CommandError,
    ControlStepUpEvidence,
    DurableControlStepUpAuthority,
    TelegramCommandName,
    create_control_step_up_evidence_pair,
    parse_command,
)

pytestmark = pytest.mark.contract

NOW = datetime(2026, 7, 29, 2, 0, tzinfo=UTC)


class _RecordingStepUpConsumer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def consume_once(
        self,
        evidence: ControlStepUpEvidence,
        *,
        callback_ref: str,
        operation: str,
    ) -> bool:
        self.calls.append((evidence.challenge_ref, callback_ref, operation))
        return True


@pytest.mark.parametrize(
    ("text", "name", "command_class", "preview", "totp"),
    [
        ("/status", TelegramCommandName.STATUS, CommandClass.QUERY, False, False),
        ("/balance", TelegramCommandName.BALANCE, CommandClass.QUERY, False, False),
        ("/orders", TelegramCommandName.ORDERS, CommandClass.QUERY, False, False),
        ("/positions", TelegramCommandName.POSITIONS, CommandClass.QUERY, False, False),
        ("/strategy", TelegramCommandName.STRATEGY, CommandClass.QUERY, False, False),
        ("/report", TelegramCommandName.REPORT, CommandClass.QUERY, False, False),
        ("/cancel order-1", TelegramCommandName.CANCEL, CommandClass.CONTROL, True, False),
        ("/exit intent-1", TelegramCommandName.EXIT, CommandClass.CONTROL, True, False),
        ("/stop", TelegramCommandName.STOP, CommandClass.CONTROL, False, False),
        ("/stop flatten", TelegramCommandName.STOP, CommandClass.CONTROL, True, True),
        ("/resume", TelegramCommandName.RESUME, CommandClass.CONTROL, True, True),
        ("/unlock_live", TelegramCommandName.UNLOCK_LIVE, CommandClass.CONTROL, True, True),
        ("/risk increase", TelegramCommandName.RISK, CommandClass.CONTROL, True, True),
    ],
)
def test_command_classification_enforces_preview_and_step_up_boundaries(
    text: str,
    name: TelegramCommandName,
    command_class: CommandClass,
    preview: bool,
    totp: bool,
) -> None:
    command = parse_command(text)

    assert command.name is name
    assert command.command_class is command_class
    assert command.requires_preview is preview
    assert command.requires_totp is totp


def test_stop_without_flatten_is_immediate_and_cannot_be_upgraded_by_callback() -> None:
    command = parse_command("/stop")

    assert command.immediate is True
    assert command.argument is None


def test_preview_is_bound_to_target_quantity_environment_snapshot_and_incident() -> None:
    book = CommandChallengeBook(clock=lambda: NOW)
    command = parse_command("/exit intent-1")
    challenge = book.issue(
        command=command,
        target_ref="intent-1",
        quantity=Decimal("0.25"),
        environment="TESTNET",
        impact="close_owned_exposure",
        snapshot_ref="sha256:" + "a" * 64,
        incident_epoch=7,
        audit_head="sha256:" + "b" * 64,
        event_watermark="sha256:" + "c" * 64,
    )

    confirmed = book.consume(
        challenge.challenge_ref,
        callback_ref="callback-1",
        now=NOW + timedelta(seconds=1),
        current_snapshot_ref="sha256:" + "a" * 64,
        current_incident_epoch=7,
    )

    assert confirmed.target_ref == "intent-1"
    assert confirmed.quantity == Decimal("0.25")
    assert confirmed.environment == "TESTNET"
    with pytest.raises(CommandError, match="challenge_replayed"):
        book.consume(
            challenge.challenge_ref,
            callback_ref="callback-2",
            now=NOW + timedelta(seconds=2),
            current_snapshot_ref="sha256:" + "a" * 64,
            current_incident_epoch=7,
        )


def test_callback_created_before_challenge_or_bound_to_stale_snapshot_is_rejected() -> None:
    book = CommandChallengeBook(clock=lambda: NOW)
    with pytest.raises(CommandError, match="challenge_not_found"):
        book.consume(
            "sha256:" + "0" * 64,
            callback_ref="callback-before-issue",
            now=NOW,
            current_snapshot_ref="sha256:" + "a" * 64,
            current_incident_epoch=1,
        )

    challenge = book.issue(
        command=parse_command("/cancel order-1"),
        target_ref="order-1",
        quantity=Decimal("1"),
        environment="TESTNET",
        impact="cancel_pending_entry",
        snapshot_ref="sha256:" + "a" * 64,
        incident_epoch=1,
        audit_head="sha256:" + "b" * 64,
        event_watermark="sha256:" + "c" * 64,
    )
    with pytest.raises(CommandError, match="challenge_context_changed"):
        book.consume(
            challenge.challenge_ref,
            callback_ref="callback-stale",
            now=NOW + timedelta(seconds=1),
            current_snapshot_ref="sha256:" + "d" * 64,
            current_incident_epoch=1,
        )


def test_resume_requires_fresh_totp_bound_to_audit_head_watermark_and_incident_epoch() -> None:
    book = CommandChallengeBook(clock=lambda: NOW)
    evidence_pair = create_control_step_up_evidence_pair()
    challenge = book.issue(
        command=parse_command("/resume"),
        target_ref="account-control",
        quantity=Decimal("0"),
        environment="TESTNET",
        impact="resume_new_exposure",
        snapshot_ref="sha256:" + "a" * 64,
        incident_epoch=9,
        audit_head="sha256:" + "b" * 64,
        event_watermark="sha256:" + "c" * 64,
    )
    with pytest.raises(CommandError, match="step_up_required"):
        book.consume(
            challenge.challenge_ref,
            callback_ref="callback-1",
            now=NOW + timedelta(seconds=1),
            current_snapshot_ref="sha256:" + "a" * 64,
            current_incident_epoch=9,
        )

    with pytest.raises(CommandError, match="step_up_binding_mismatch"):
        book.consume(
            challenge.challenge_ref,
            callback_ref="callback-2",
            now=NOW + timedelta(seconds=2),
            current_snapshot_ref="sha256:" + "a" * 64,
            current_incident_epoch=9,
            step_up=evidence_pair.issuer.issue(
                challenge_ref=challenge.challenge_ref,
                incident_epoch=8,
                audit_head="sha256:" + "b" * 64,
                event_watermark="sha256:" + "c" * 64,
                verified_at=NOW + timedelta(seconds=2),
            ),
        )

    consumed = book.consume(
        challenge.challenge_ref,
        callback_ref="callback-3",
        now=NOW + timedelta(seconds=3),
        current_snapshot_ref="sha256:" + "a" * 64,
        current_incident_epoch=9,
        step_up=evidence_pair.issuer.issue(
            challenge_ref=challenge.challenge_ref,
            incident_epoch=9,
            audit_head="sha256:" + "b" * 64,
            event_watermark="sha256:" + "c" * 64,
            verified_at=NOW + timedelta(seconds=3),
        ),
    )
    assert consumed.command.name is TelegramCommandName.RESUME


async def test_durable_step_up_binding_can_be_verified_before_consumption() -> None:
    evidence_pair = create_control_step_up_evidence_pair()
    consumer = _RecordingStepUpConsumer()
    authority = DurableControlStepUpAuthority(
        verifier=evidence_pair.verifier,
        consumer=consumer,
    )
    challenge_ref = "sha256:" + "d" * 64
    evidence = evidence_pair.issuer.issue(
        challenge_ref=challenge_ref,
        incident_epoch=11,
        audit_head="sha256:" + "e" * 64,
        event_watermark="sha256:" + "f" * 64,
        verified_at=NOW,
    )

    verified = authority.verify_binding(
        evidence,
        challenge_ref=challenge_ref,
        incident_epoch=11,
        audit_head="sha256:" + "e" * 64,
        event_watermark="sha256:" + "f" * 64,
        issued_at=NOW,
        expires_at=NOW + timedelta(seconds=60),
        now=NOW,
    )

    assert verified is evidence
    assert consumer.calls == []

    consumed = await authority.consume_verified(
        verified,
        callback_ref="callback-split-step-up",
        operation="EMERGENCY_FLATTEN",
    )

    assert consumed is evidence
    assert consumer.calls == [
        (challenge_ref, "callback-split-step-up", "EMERGENCY_FLATTEN")
    ]
