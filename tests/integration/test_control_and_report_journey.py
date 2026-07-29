"""부분체결→cancel/fill→stop→reconnect→Telegram report의 US2 통합 여정."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.control.telegram.commands import (
    ControlStepUpEvidence,
    DurableControlStepUpAuthority,
    create_control_step_up_evidence_pair,
)
from money_pipe.domain.enums import MarketType, OrderSide
from money_pipe.exchange.gate.events import (
    GateAccountSnapshot,
    GateFillEvidence,
    GateOrderEvidence,
)
from money_pipe.execution.control_service import (
    AuthoritativeControlSnapshot,
    ControlAction,
    ControlOrder,
    ControlService,
    ControlServiceError,
)
from money_pipe.execution.execution_control import (
    ExecutionAccount,
    ExecutionControl,
    ExecutionControlState,
)
from money_pipe.execution.outbox import AuthorityEpochs
from money_pipe.execution.reconciliation import ReconnectReconciler, ReconnectState
from money_pipe.reporting.performance import PerformanceEvent, build_performance_reports
from money_pipe.reporting.status import (
    BalanceStatus,
    HealthStatus,
    OrderStatus,
    PositionStatus,
    StatusReportError,
    StatusSnapshot,
    render_status_report,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 7, 29, 5, 0, tzinfo=UTC)
D = Decimal


def _sha(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode()).hexdigest()


HASHED_ACCOUNT = _sha("account")


class MutableSnapshotReader:
    def __init__(self, snapshot: AuthoritativeControlSnapshot) -> None:
        self.snapshot = snapshot

    async def read(self) -> AuthoritativeControlSnapshot:
        return self.snapshot


class RecordingActionWriter:
    def __init__(self) -> None:
        self.cancelled: list[tuple[str, ...]] = []
        self.closes: list[tuple[str, Decimal, int]] = []

    async def cancel_orders(
        self,
        order_ids: tuple[str, ...],
        *,
        incident_epoch: int,
    ) -> None:
        self.cancelled.append(order_ids)

    async def fenced_close(
        self,
        target_ref: str,
        quantity: Decimal,
        *,
        incident_epoch: int,
    ) -> None:
        self.closes.append((target_ref, quantity, incident_epoch))


class MutableClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _DurableStepUpConsumer:
    def __init__(self) -> None:
        self.consumed_challenges: set[str] = set()
        self.consumed_callbacks: set[str] = set()

    async def consume_once(
        self,
        evidence: ControlStepUpEvidence,
        *,
        callback_ref: str,
        operation: str,
    ) -> bool:
        del operation
        if (
            evidence.challenge_ref in self.consumed_challenges
            or callback_ref in self.consumed_callbacks
        ):
            return False
        self.consumed_challenges.add(evidence.challenge_ref)
        self.consumed_callbacks.add(callback_ref)
        return True


def _control() -> ExecutionControl:
    return ExecutionControl(
        account=ExecutionAccount(environment="TESTNET", hashed_account=HASHED_ACCOUNT),
        state=ExecutionControlState.RUNNING,
        live_state="LOCKED",
        authority=AuthorityEpochs(_sha("attestation"), 0, 0),
        incident_epoch=0,
        reason="reconciled",
        version=0,
        updated_at=NOW,
    )


def test_status_projection_rejects_secret_bearing_free_text() -> None:
    with pytest.raises(StatusReportError, match="secret_safe_status_text_required"):
        StatusSnapshot(
            environment="TESTNET",
            mode="MANUAL",
            market=MarketType.SPOT,
            masked_subaccount="bot-***-7f2a",
            balances=(),
            orders=(),
            positions=(),
            realized_pnl=D("0"),
            fees=D("0"),
            funding=D("0"),
            risk_summary="api_secret=must-not-render",
            health=HealthStatus(
                live_locked=True,
                execution_state="RUNNING",
                data_age=timedelta(0),
                clock_skew=timedelta(0),
                mismatch_age=None,
                event_watermark=_sha("safe-watermark"),
            ),
            next_actions=("대기",),
        )


async def test_partial_fill_cancel_race_stop_reconnect_and_report() -> None:
    reader = MutableSnapshotReader(
        AuthoritativeControlSnapshot(
            snapshot_ref=_sha("control-before-stop"),
            environment="TESTNET",
            hashed_account=HASHED_ACCOUNT,
            owned_quantity=D("0.40"),
            orders=(
                ControlOrder(
                    order_id="entry-remaining",
                    target_ref="intent-1",
                    bot_owned=True,
                    exposure_increasing=True,
                    protective=False,
                ),
                ControlOrder(
                    order_id="protective-stop",
                    target_ref="intent-1",
                    bot_owned=True,
                    exposure_increasing=False,
                    protective=True,
                ),
            ),
            orphaned=False,
            reconciled=True,
            audit_head=_sha("audit-head"),
            event_watermark=_sha("watermark-before"),
            captured_at=NOW,
        )
    )
    writer = RecordingActionWriter()
    clock = MutableClock(NOW)
    service = ControlService(
        control=_control(),
        snapshot_reader=reader,
        action_writer=writer,
        clock=clock,
    )

    stopped = await service.stop_new_exposure()

    assert stopped.control.state is ExecutionControlState.PAUSE_NEW_EXPOSURE
    assert writer.cancelled == [("entry-remaining",)]
    assert "protective-stop" in stopped.preserved_order_ids

    reconnect = ReconnectReconciler()
    disconnected = reconnect.mark_disconnected(
        ReconnectState(
            environment="TESTNET",
            hashed_account=HASHED_ACCOUNT,
            known_fill_ids=("partial-1",),
            internal_order_states=(("entry-remaining", "CANCELLING"),),
            event_watermark=NOW,
        ),
        at=NOW,
    )
    merged = reconnect.merge(
        disconnected,
        GateAccountSnapshot.build(
            environment="TESTNET",
            hashed_account=HASHED_ACCOUNT,
            captured_at=NOW + timedelta(seconds=3),
            overlap_from=NOW - timedelta(minutes=2),
            orders=(
                GateOrderEvidence(
                    order_id="entry-remaining",
                    state="CANCELLED",
                    client_text="t-h1abcdefghijklmnopqrstuvwx12",
                    bot_owned=True,
                    exposure_increasing=True,
                    protective=False,
                ),
            ),
            fills=(
                GateFillEvidence("partial-1", "entry-remaining", D("0.40"), NOW),
                GateFillEvidence(
                    "late-fill-2",
                    "entry-remaining",
                    D("0.10"),
                    NOW + timedelta(seconds=1),
                ),
            ),
            positions=(),
            balances=(("USDT", D("950")), ("SYN", D("0.50"))),
        ),
        now=NOW + timedelta(seconds=4),
    )
    assert merged.new_fill_ids == ("late-fill-2",)
    assert merged.risk_blocked is False

    clock.now = NOW + timedelta(seconds=4)
    reader.snapshot = AuthoritativeControlSnapshot(
        snapshot_ref=_sha("control-after-reconcile"),
        environment="TESTNET",
        hashed_account=HASHED_ACCOUNT,
        owned_quantity=D("0.50"),
        orders=(
            ControlOrder(
                order_id="protective-stop",
                target_ref="intent-1",
                bot_owned=True,
                exposure_increasing=False,
                protective=True,
            ),
        ),
        orphaned=False,
        reconciled=True,
        audit_head=_sha("audit-after"),
        event_watermark=_sha("watermark-after"),
        captured_at=NOW + timedelta(seconds=4),
    )
    exit_preview = await service.prepare(
        action=ControlAction.EXIT,
        target_ref="intent-1",
        quantity=D("0.50"),
        impact="close_owned_exposure",
    )
    exited = await service.confirm(
        exit_preview.preview_ref,
        callback_ref="callback-exit",
    )
    assert exited.close_quantity == D("0.50")
    assert writer.closes == [("intent-1", D("0.50"), 1)]

    report = render_status_report(
        StatusSnapshot(
            environment="TESTNET",
            mode="MANUAL",
            market=MarketType.SPOT,
            masked_subaccount="bot-***-7f2a",
            balances=(
                BalanceStatus("USDT", D("950"), D("950")),
                BalanceStatus("SYN", D("0.50"), D("0.50")),
            ),
            orders=(
                OrderStatus(
                    "protective-stop",
                    "SYN_USDT",
                    OrderSide.SELL,
                    "WORKING",
                    D("0.50"),
                    D("0"),
                    protective=True,
                ),
            ),
            positions=(
                PositionStatus(
                    symbol="SYN_USDT",
                    signed_quantity=D("0.50"),
                    leverage=None,
                    average_entry=D("100"),
                    mark_price=D("98"),
                    unrealized_pnl=D("-1"),
                    liquidation=False,
                    adl=False,
                ),
            ),
            realized_pnl=D("0"),
            fees=D("0.10"),
            funding=D("0"),
            risk_summary="신규 노출 중지",
            health=HealthStatus(
                live_locked=True,
                execution_state="PAUSE_NEW_EXPOSURE",
                data_age=timedelta(seconds=4),
                clock_skew=timedelta(0),
                mismatch_age=None,
                event_watermark=_sha("watermark-after"),
            ),
            next_actions=("재조정 확인", "잔여 종료 확인"),
        )
    )
    performance = build_performance_reports(
        (
            PerformanceEvent(
                occurred_at=NOW,
                realized_pnl=D("2"),
                unrealized_pnl_change=D("-1"),
                fees=D("0.10"),
                funding=D("-0.05"),
            ),
        ),
        as_of=NOW,
    )

    assert "TESTNET" in report
    assert "PAUSE_NEW_EXPOSURE" in report
    assert "protective-stop" in report
    assert "API" not in report
    assert performance.daily.net_pnl == D("0.85")


async def test_resume_requires_reconciled_snapshot_and_fresh_bound_step_up() -> None:
    reader = MutableSnapshotReader(
        AuthoritativeControlSnapshot(
            snapshot_ref=_sha("resume-snapshot"),
            environment="TESTNET",
            hashed_account=HASHED_ACCOUNT,
            owned_quantity=D("0"),
            orders=(),
            orphaned=False,
            reconciled=True,
            audit_head=_sha("audit-resume"),
            event_watermark=_sha("watermark-resume"),
            captured_at=NOW,
        )
    )
    evidence_pair = create_control_step_up_evidence_pair()
    service = ControlService(
        control=_control(),
        snapshot_reader=reader,
        action_writer=RecordingActionWriter(),
        clock=lambda: NOW,
        step_up_authority=DurableControlStepUpAuthority(
            verifier=evidence_pair.verifier,
            consumer=_DurableStepUpConsumer(),
        ),
    )
    await service.stop_new_exposure()
    preview = await service.prepare(
        action=ControlAction.RESUME,
        target_ref="account-control",
        quantity=D("0"),
        impact="resume_new_exposure",
    )

    resumed = await service.confirm(
        preview.preview_ref,
        callback_ref="callback-resume",
        step_up=evidence_pair.issuer.issue(
            challenge_ref=preview.preview_ref,
            incident_epoch=1,
            audit_head=_sha("audit-resume"),
            event_watermark=_sha("watermark-resume"),
            verified_at=NOW,
        ),
    )

    assert resumed.control.state is ExecutionControlState.RUNNING
    assert resumed.control.incident_epoch == 1


async def test_resume_fails_closed_without_durable_step_up_consumer() -> None:
    reader = MutableSnapshotReader(
        AuthoritativeControlSnapshot(
            snapshot_ref=_sha("resume-without-durable-consumer"),
            environment="TESTNET",
            hashed_account=HASHED_ACCOUNT,
            owned_quantity=D("0"),
            orders=(),
            orphaned=False,
            reconciled=True,
            audit_head=_sha("audit-resume"),
            event_watermark=_sha("watermark-resume"),
            captured_at=NOW,
        )
    )
    service = ControlService(
        control=_control(),
        snapshot_reader=reader,
        action_writer=RecordingActionWriter(),
        clock=lambda: NOW,
    )
    await service.stop_new_exposure()
    preview = await service.prepare(
        action=ControlAction.RESUME,
        target_ref="account-control",
        quantity=D("0"),
        impact="resume_new_exposure",
    )
    evidence_pair = create_control_step_up_evidence_pair()
    evidence = evidence_pair.issuer.issue(
        challenge_ref=preview.preview_ref,
        incident_epoch=preview.incident_epoch,
        audit_head=preview.audit_head,
        event_watermark=preview.event_watermark,
        verified_at=NOW,
    )

    with pytest.raises(
        ControlServiceError,
        match="durable_control_step_up_required",
    ):
        await service.confirm(
            preview.preview_ref,
            callback_ref="callback-without-durable-step-up",
            step_up=evidence,
        )
