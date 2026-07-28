"""WebSocket 단절 뒤 겹치는 REST 체결·watermark·고아 상태 재조정 계약."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.exchange.gate.events import (
    GateAccountSnapshot,
    GateFillEvidence,
    GateOrderEvidence,
    GatePositionEvidence,
    GateWebSocketHint,
)
from money_pipe.execution.reconciliation import (
    ReconciliationError,
    ReconnectReconciler,
    ReconnectState,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 7, 29, 3, 0, tzinfo=UTC)


def _sha(label: str) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(label.encode()).hexdigest()


ACCOUNT = _sha("account")


def test_websocket_event_is_only_a_hint_and_cannot_mutate_authoritative_state() -> None:
    state = ReconnectState(
        environment="TESTNET",
        hashed_account=ACCOUNT,
        known_fill_ids=("trade-1",),
        internal_order_states=(("order-1", "WORKING"),),
        event_watermark=NOW - timedelta(seconds=5),
    )
    reconciler = ReconnectReconciler()

    hinted = reconciler.observe_websocket_hint(
        state,
        GateWebSocketHint(
            channel="orders",
            event_ref="ws-event-1",
            observed_at=NOW,
        ),
    )

    assert hinted.known_fill_ids == ("trade-1",)
    assert hinted.internal_order_states == (("order-1", "WORKING"),)
    assert hinted.event_watermark == NOW - timedelta(seconds=5)
    assert hinted.last_ws_hint_at == NOW


def test_reconnect_merges_overlapping_fills_once_and_venue_order_state_wins() -> None:
    reconciler = ReconnectReconciler(overlap=timedelta(minutes=2))
    disconnected = reconciler.mark_disconnected(
        ReconnectState(
            environment="TESTNET",
            hashed_account=ACCOUNT,
            known_fill_ids=("trade-1",),
            internal_order_states=(("order-1", "WORKING"),),
            event_watermark=NOW - timedelta(minutes=1),
        ),
        at=NOW,
    )
    snapshot = GateAccountSnapshot.build(
        environment="TESTNET",
        hashed_account=ACCOUNT,
        captured_at=NOW + timedelta(seconds=5),
        overlap_from=NOW - timedelta(minutes=3),
        orders=(
            GateOrderEvidence(
                order_id="order-1",
                state="FILLED",
                client_text="t-h1abcdefghijklmnopqrstuvwx12",
                bot_owned=True,
                exposure_increasing=True,
                protective=False,
            ),
        ),
        fills=(
            GateFillEvidence("trade-1", "order-1", Decimal("0.10"), NOW - timedelta(seconds=1)),
            GateFillEvidence("trade-2", "order-1", Decimal("0.15"), NOW + timedelta(seconds=1)),
        ),
        positions=(),
        balances=(("USDT", Decimal("975")),),
    )

    result = reconciler.merge(disconnected, snapshot, now=NOW + timedelta(seconds=6))

    assert result.new_fill_ids == ("trade-2",)
    assert result.state.known_fill_ids == ("trade-1", "trade-2")
    assert result.state.internal_order_states == (("order-1", "FILLED"),)
    assert result.state.event_watermark == NOW + timedelta(seconds=1)
    assert result.risk_blocked is False


def test_orphan_order_or_position_is_reported_and_never_auto_cancelled_or_adopted() -> None:
    reconciler = ReconnectReconciler()
    state = reconciler.mark_disconnected(
        ReconnectState(environment="TESTNET", hashed_account=ACCOUNT),
        at=NOW,
    )
    snapshot = GateAccountSnapshot.build(
        environment="TESTNET",
        hashed_account=ACCOUNT,
        captured_at=NOW + timedelta(seconds=1),
        overlap_from=NOW - timedelta(minutes=2),
        orders=(
            GateOrderEvidence(
                order_id="external-order",
                state="WORKING",
                client_text=None,
                bot_owned=False,
                exposure_increasing=True,
                protective=False,
            ),
        ),
        fills=(),
        positions=(
            GatePositionEvidence(
                contract="BTC_USDT",
                signed_size=Decimal("1"),
                bot_owned=False,
                liquidation=False,
                adl=False,
            ),
        ),
        balances=(("USDT", Decimal("1000")),),
    )

    result = reconciler.merge(state, snapshot, now=NOW + timedelta(seconds=2))

    assert result.orphan_order_ids == ("external-order",)
    assert result.orphan_position_ids == ("BTC_USDT",)
    assert result.auto_cancel_order_ids == ()
    assert result.adopted_position_ids == ()
    assert result.risk_blocked is True


def test_reconnect_over_two_minutes_remains_blocked_and_marks_deadline_failure() -> None:
    reconciler = ReconnectReconciler(rebuild_deadline=timedelta(minutes=2))
    state = reconciler.mark_disconnected(
        ReconnectState(environment="TESTNET", hashed_account=ACCOUNT),
        at=NOW,
    )
    snapshot = GateAccountSnapshot.build(
        environment="TESTNET",
        hashed_account=ACCOUNT,
        captured_at=NOW + timedelta(minutes=2, seconds=1),
        overlap_from=NOW - timedelta(minutes=2),
        orders=(),
        fills=(),
        positions=(),
        balances=(("USDT", Decimal("1000")),),
    )

    result = reconciler.merge(
        state,
        snapshot,
        now=NOW + timedelta(minutes=2, seconds=1),
    )

    assert result.rebuild_deadline_missed is True
    assert result.risk_blocked is True


def test_snapshot_from_another_hashed_account_is_rejected_before_merge() -> None:
    reconciler = ReconnectReconciler()
    state = reconciler.mark_disconnected(
        ReconnectState(environment="TESTNET", hashed_account=ACCOUNT),
        at=NOW,
    )
    other_account = GateAccountSnapshot.build(
        environment="TESTNET",
        hashed_account=_sha("other-account"),
        captured_at=NOW + timedelta(seconds=1),
        overlap_from=NOW - timedelta(minutes=2),
        orders=(),
        fills=(),
        positions=(),
        balances=(("USDT", Decimal("1000")),),
    )

    with pytest.raises(ReconciliationError, match="reconnect_account_binding_mismatch"):
        reconciler.merge(state, other_account, now=NOW + timedelta(seconds=2))
