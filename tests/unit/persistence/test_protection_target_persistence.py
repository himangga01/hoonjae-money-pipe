"""Persistence behavior for fail-closed spot and perpetual target replacement."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import NAMESPACE_URL, uuid5

from tests.unit.execution.test_pre_send import METADATA_HASH, _envelope, _preview
from tests.unit.persistence.test_durable_manual_uow import (
    FakeSession,
    FakeSessionFactory,
    _active_reservation,
    _intent,
    _payload,
)

from money_pipe.domain.enums import MarketType, OrderLegType, VenueQuantityUnit
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.execution.gate_result import (
    GateOrderDisposition,
    GateOrderResult,
    GateVenueState,
    NormalizedGateFill,
    VenueOrderState,
)
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.execution.dispatcher import SendResult
from money_pipe.execution.execution_control import ExecutionControlState
from money_pipe.execution.outbox import (
    OutboxClaim,
    OutboxKind,
    OutboxMessage,
    OutboxState,
)
from money_pipe.execution.protection import ProtectionPlan
from money_pipe.persistence import repository as persistence
from money_pipe.persistence.models import (
    ExchangeOrderRow,
    ExecutionControlRow,
    ExecutionIncidentRow,
    OrderLegRow,
    OrderReconciliationRow,
    OutboxMessageRow,
    OwnedQuantityLedgerRow,
    ProtectionGenerationRow,
)
from money_pipe.persistence.repository import (
    SqlAlchemyOutboxRepository,
    _execution_control_row,
    _intent_row,
    _persist_protection_order_plan,
)


async def test_spot_protection_persists_stop_but_no_external_target_orders() -> None:
    envelope = _envelope()
    session = FakeSession()
    plan = ProtectionPlan(
        generation=1,
        desired_quantity=Decimal("2"),
        target_quantities=(Decimal("2"),),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        reduce_only=False,
        create_before_cancel=False,
    )

    await _persist_protection_order_plan(
        cast(Any, session),
        intent=_intent_row(_intent(envelope)),
        envelope=envelope,
        plan=plan,
        now=envelope.preview.created_at,
    )

    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    orders = [row for row in session.added if isinstance(row, ExchangeOrderRow)]
    outboxes = [row for row in session.added if isinstance(row, OutboxMessageRow)]
    assert [row.leg_type for row in legs] == [OrderLegType.STOP.value]
    assert len(orders) == 1
    assert len(outboxes) == 1


def _perpetual_envelope():
    terms = FuturesExecutionTerms(
        symbol="SYN_USDT",
        metadata_hash=METADATA_HASH,
        quanto_multiplier=Decimal("0.001"),
        contract_quantum=Decimal("1"),
        contract_min=Decimal("1"),
        contract_max=Decimal("1000000"),
        price_tick=Decimal("0.01"),
    )
    return _envelope(
        preview=_preview(
            market=MarketType.PERPETUAL,
            leverage=Decimal("2"),
            budget=Decimal("100"),
            futures_execution_terms=terms,
        )
    )


async def _installed_perpetual_target(
    *,
    quantity: Decimal = Decimal("3"),
) -> tuple[
    object,
    FakeSession,
    object,
    ProtectionGenerationRow,
    OrderLegRow,
    ExchangeOrderRow,
    OutboxMessageRow,
]:
    envelope = _perpetual_envelope()
    session = FakeSession(payload=_payload(envelope))
    intent = _intent_row(_intent(envelope))
    session.intent = intent
    session.add(intent)
    control = _execution_control_row(envelope, live_state="LOCKED")
    session.control = control
    session.add(control)
    plan = ProtectionPlan(
        generation=1,
        desired_quantity=quantity,
        target_quantities=(quantity,),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        reduce_only=True,
        create_before_cancel=False,
    )
    await _persist_protection_order_plan(
        cast(Any, session),
        intent=intent,
        envelope=envelope,
        plan=plan,
        now=envelope.preview.created_at,
    )
    target_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow) and row.leg_type == OrderLegType.TARGET.value
    )
    target_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow) and row.leg_id == target_leg.leg_id
    )
    target_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == target_order.exchange_order_id
    )
    target_leg.state = "WORKING"
    target_order.state = "WORKING"
    target_order.gate_order_id = "812345"
    target_outbox.state = OutboxState.ACKED.value
    protection = ProtectionGenerationRow(
        protection_generation_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:target-protection")
        ),
        intent_id=intent.intent_id,
        generation=1,
        owner_kind="VENUE_STOP",
        state="ACTIVE",
        lease_owner=None,
        fencing_token=0,
        lease_until=None,
        protected_quantity=quantity,
        stop_trigger=envelope.preview.stop_price,
        quantity_unit=VenueQuantityUnit.CONTRACT.value,
        next_exit_sequence=1,
        active_stop_exchange_order_id=None,
        pending_stop_exchange_order_id=None,
        target_revision=1,
        target_state="ACTIVE",
        target_sized_quantity=quantity,
        updated_at=envelope.preview.created_at,
    )
    session.add(protection)
    return (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        target_outbox,
    )


def _complete_reconciliation(
    order: ExchangeOrderRow,
    *,
    now,
) -> OrderReconciliationRow:
    return OrderReconciliationRow(
        exchange_order_id=order.exchange_order_id,
        next_poll_at=None,
        lease_owner=None,
        lease_until=None,
        fencing_token=0,
        fill_stable_after=now,
        last_snapshot_hash="sha256:" + "1" * 64,
        same_snapshot_count=2,
        last_error_label=None,
        last_polled_at=now,
        completed_at=now,
        created_at=now,
        updated_at=now,
    )


def _owned(
    *,
    intent_id: str,
    source_kind: str,
    source_id: str,
    quantity: Decimal,
    now,
) -> OwnedQuantityLedgerRow:
    return OwnedQuantityLedgerRow(
        ledger_entry_id=str(
            uuid5(
                NAMESPACE_URL,
                f"money-pipe:test:owned:{intent_id}:{source_kind}:{source_id}",
            )
        ),
        intent_id=intent_id,
        source_kind=source_kind,
        source_id=source_id,
        signed_quantity=quantity,
        currency="SYN_USDT",
        created_at=now,
    )


def _claim_target_create(
    *,
    envelope,
    session: FakeSession,
    intent,
    protection: ProtectionGenerationRow,
    target_leg: OrderLegRow,
    target_order: ExchangeOrderRow,
    target_outbox: OutboxMessageRow,
    now,
) -> OutboxClaim:
    reservation = _active_reservation(envelope, state="SUBMITTED")
    reservation.intent_id = intent.intent_id
    session.reservation = reservation
    session.add(reservation)
    intent.state = "WORKING"
    protection.target_state = "CREATING"
    target_leg.state = "SUBMITTING"
    target_order.state = "UNKNOWN_IN_FLIGHT"
    target_order.gate_order_id = None
    target_outbox.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    target_outbox.claim_owner = "worker-target-create"
    target_outbox.fencing_token = 1
    target_outbox.claim_until = now + timedelta(seconds=30)
    return OutboxClaim(
        target_outbox.outbox_id,
        target_outbox.claim_owner,
        target_outbox.fencing_token,
        target_outbox.claim_until,
    )


async def test_perpetual_resize_persists_one_exact_cancel_for_old_revision() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        _,
        target_order,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)

    await persistence._begin_target_drain(
        cast(Any, session),
        intent=intent,
        protection=protection,
        now=now,
    )
    await persistence._begin_target_drain(
        cast(Any, session),
        intent=intent,
        protection=protection,
        now=now,
    )

    cancels = [
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
    ]
    assert protection.target_state == "DRAINING"
    assert len(cancels) == 1
    assert cancels[0].exchange_order_id == target_order.exchange_order_id


async def test_cancel_unknown_keeps_new_target_revision_at_zero() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    await persistence._begin_target_drain(
        cast(Any, session),
        intent=intent,
        protection=protection,
        now=now,
    )
    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
    )
    cancel.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    target_leg.state = "CANCELLED"
    target_order.state = VenueOrderState.CANCELLED.value
    target_order.terminal_at = now
    session.add(_complete_reconciliation(target_order, now=now))
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="910001",
            quantity=Decimal("3"),
            now=now,
        )
    )

    advanced = await persistence._advance_target_replacement_if_safe(
        cast(Any, session),
        intent=intent,
        protection=protection,
        envelope=envelope,
        now=now,
    )

    assert advanced is False
    assert protection.target_revision == 1
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_terminal_stable_old_target_waits_for_position_reconciliation() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    await persistence._begin_target_drain(
        cast(Any, session),
        intent=intent,
        protection=protection,
        now=now,
    )
    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
    )
    cancel.state = OutboxState.ACKED.value
    target_leg.state = "CANCELLED"
    target_order.state = VenueOrderState.CANCELLED.value
    target_order.terminal_at = now
    session.add(_complete_reconciliation(target_order, now=now))
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="910002",
            quantity=Decimal("3"),
            now=now,
        )
    )
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="EXIT",
            source_id="920002",
            quantity=Decimal("-1"),
            now=now,
        )
    )

    advanced = await persistence._advance_target_replacement_if_safe(
        cast(Any, session),
        intent=intent,
        protection=protection,
        envelope=envelope,
        now=now,
    )

    assert advanced is False
    assert protection.target_revision == 1
    assert protection.target_state == "DRAINING"
    assert protection.target_sized_quantity == Decimal("3")
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_negative_owned_target_drain_latches_without_rolling_back() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    await persistence._begin_target_drain(
        cast(Any, session),
        intent=intent,
        protection=protection,
        now=now,
    )
    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
    )
    cancel.state = OutboxState.ACKED.value
    target_leg.state = VenueOrderState.CANCELLED.value
    target_order.state = VenueOrderState.CANCELLED.value
    target_order.terminal_at = now
    session.add(_complete_reconciliation(target_order, now=now))
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="EXIT",
            source_id="920003",
            quantity=Decimal("-1"),
            now=now,
        )
    )

    advanced = await persistence._advance_target_replacement_if_safe(
        cast(Any, session),
        intent=intent,
        protection=protection,
        envelope=envelope,
        now=now,
    )

    assert advanced is False
    assert protection.target_state == "DRAINING"
    control = cast(ExecutionControlRow, session.control)
    assert control.state == ExecutionControlState.LATCHED_CRITICAL.value
    assert control.reason == "negative_owned_quantity"
    assert intent.state == "LATCHED_CRITICAL"


def test_cancelled_partial_target_remains_terminal_in_order_state() -> None:
    fill = NormalizedGateFill(
        gate_trade_id="930001",
        quantity=Decimal("1"),
        price=Decimal("110"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
        close_quantity=Decimal("1"),
        settle_currency="USDT",
    )
    result = GateOrderResult.build(
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:cancelled-partial-target")
        ),
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "2" * 64,
        gate_order_id="812346",
        venue_state=VenueOrderState.CANCELLED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal("1"),
        order_left=Decimal("2"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("1"),
        fills=(fill,),
        finish_as="cancelled",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    assert persistence._exchange_order_state(result) == VenueOrderState.CANCELLED.value


async def test_target_cancel_ack_merges_fill_and_schedules_terminal_stability() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    await persistence._begin_target_drain(
        cast(Any, session),
        intent=intent,
        protection=protection,
        now=now,
    )
    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
    )
    cancel.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    cancel.claim_owner = "worker-target-cancel"
    cancel.fencing_token = 1
    cancel.claim_until = now + timedelta(seconds=30)
    claim = OutboxClaim(
        cancel.outbox_id,
        cancel.claim_owner,
        cancel.fencing_token,
        cancel.claim_until,
    )
    fill = NormalizedGateFill(
        gate_trade_id="930002",
        quantity=Decimal("1"),
        price=Decimal("110"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
        close_quantity=Decimal("1"),
        settle_currency="USDT",
    )
    result = GateOrderResult.build(
        exchange_order_id=target_order.exchange_order_id,
        client_text=target_order.client_text,
        logical_submission_hash=target_order.logical_submission_hash,
        gate_order_id=target_order.gate_order_id,
        venue_state=VenueOrderState.CANCELLED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal("1"),
        order_left=Decimal("2"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(fill,),
        finish_as="cancelled",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    reconciliation = next(
        row
        for row in session.added
        if isinstance(row, OrderReconciliationRow)
        and row.exchange_order_id == target_order.exchange_order_id
    )
    exits = [
        row
        for row in session.added
        if isinstance(row, OwnedQuantityLedgerRow) and row.source_kind == "EXIT"
    ]
    assert cancel.state == OutboxState.ACKED.value
    assert target_order.state == VenueOrderState.CANCELLED.value
    assert target_leg.state == VenueOrderState.CANCELLED.value
    assert [row.signed_quantity for row in exits] == [Decimal("-1")]
    assert reconciliation.completed_at is None
    assert reconciliation.next_poll_at == now
    assert protection.target_state == "DRAINING"


async def test_stale_target_revision_is_poisoned_inside_send_fence() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        _,
        _,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    protection.target_state = "DRAINING"
    target_outbox.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    target_outbox.claim_owner = "worker-stale-target"
    target_outbox.fencing_token = 1
    target_outbox.claim_until = now + timedelta(seconds=30)
    target_outbox.fixed_request_expiry = now + timedelta(seconds=20)
    target_outbox.request_started_at = now
    session.outbox = target_outbox
    session.control = _execution_control_row(envelope, live_state="LOCKED")
    claim = OutboxClaim(
        target_outbox.outbox_id,
        target_outbox.claim_owner,
        target_outbox.fencing_token,
        target_outbox.claim_until,
    )

    async with SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).hold_send_fence(
        claim,
        expected_authority=envelope.authority,
        now=now,
        capability=_mint_order_authority(),
    ) as fence:
        assert fence is None

    assert target_outbox.state == OutboxState.POISON.value
    assert target_outbox.poison_reason == "stale_target_revision"


async def test_all_working_target_orders_activate_creating_revision() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        _,
        _,
        _,
    ) = await _installed_perpetual_target()
    protection.target_state = "CREATING"

    activated = await persistence._mark_target_revision_active_if_ready(
        cast(Any, session),
        intent=intent,
        protection=protection,
        now=envelope.preview.created_at,
    )

    assert activated is True
    assert protection.target_state == "ACTIVE"


async def test_cancelled_or_failed_target_cannot_activate_creating_revision() -> None:
    for terminal_state in (
        VenueOrderState.CANCELLED.value,
        VenueOrderState.FAILED.value,
    ):
        (
            envelope,
            session,
            intent,
            protection,
            target_leg,
            target_order,
            _,
        ) = await _installed_perpetual_target()
        protection.target_state = "CREATING"
        target_leg.state = terminal_state
        target_order.state = terminal_state

        activated = await persistence._mark_target_revision_active_if_ready(
            cast(Any, session),
            intent=intent,
            protection=protection,
            now=envelope.preview.created_at,
        )

        assert activated is False
        assert protection.target_state == "DRAINING"


async def test_cancelled_target_create_ack_waits_for_position_reconciliation() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    claim = _claim_target_create(
        envelope=envelope,
        session=session,
        intent=intent,
        protection=protection,
        target_leg=target_leg,
        target_order=target_order,
        target_outbox=target_outbox,
        now=now,
    )
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="940001",
            quantity=Decimal("3"),
            now=now,
        )
    )
    result = GateOrderResult.build(
        exchange_order_id=target_order.exchange_order_id,
        client_text=target_order.client_text,
        logical_submission_hash=target_order.logical_submission_hash,
        gate_order_id="812347",
        venue_state=VenueOrderState.CANCELLED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal(0),
        order_left=Decimal("3"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(),
        finish_as="cancelled",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    reconciliation = next(
        row
        for row in session.added
        if isinstance(row, OrderReconciliationRow)
        and row.exchange_order_id == target_order.exchange_order_id
    )
    assert protection.target_state == "DRAINING"
    assert reconciliation.completed_at is None
    reconciliation.completed_at = now + timedelta(seconds=1)

    advanced = await persistence._resume_target_replacement(
        cast(Any, session),
        intent=intent,
        now=now + timedelta(seconds=1),
    )

    assert advanced is False
    assert protection.target_revision == 1
    assert protection.target_state == "DRAINING"
    assert protection.target_sized_quantity == Decimal("3")


async def test_filled_target_create_ack_closes_after_stable_owned_zero() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    claim = _claim_target_create(
        envelope=envelope,
        session=session,
        intent=intent,
        protection=protection,
        target_leg=target_leg,
        target_order=target_order,
        target_outbox=target_outbox,
        now=now,
    )
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    stop_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    stop_leg.state = VenueOrderState.WORKING.value
    stop_order.state = VenueOrderState.WORKING.value
    stop_order.gate_order_id = "812349"
    stop_outbox.state = OutboxState.ACKED.value
    protection.active_stop_exchange_order_id = stop_order.exchange_order_id
    protection.pending_stop_exchange_order_id = None
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="940002",
            quantity=Decimal("3"),
            now=now,
        )
    )
    fill = NormalizedGateFill(
        gate_trade_id="940003",
        quantity=Decimal("3"),
        price=Decimal("110"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
        close_quantity=Decimal("3"),
        settle_currency="USDT",
    )
    result = GateOrderResult.build(
        exchange_order_id=target_order.exchange_order_id,
        client_text=target_order.client_text,
        logical_submission_hash=target_order.logical_submission_hash,
        gate_order_id="812348",
        venue_state=VenueOrderState.FILLED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal("3"),
        order_left=Decimal(0),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(fill,),
        finish_as="filled",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert any(
        isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
        and row.exchange_order_id == stop_order.exchange_order_id
        for row in session.added
    )
    assert intent.state == "COMPLETED"
    reconciliation = next(
        row
        for row in session.added
        if isinstance(row, OrderReconciliationRow)
        and row.exchange_order_id == target_order.exchange_order_id
    )
    assert protection.target_state == "DRAINING"
    reconciliation.completed_at = now + timedelta(seconds=1)

    advanced = await persistence._resume_target_replacement(
        cast(Any, session),
        intent=intent,
        now=now + timedelta(seconds=1),
    )

    assert advanced is True
    assert protection.target_state == "CLOSED"
    assert protection.target_sized_quantity == Decimal(0)


async def test_partial_target_fill_resizes_stop_to_owned_residue() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    claim = _claim_target_create(
        envelope=envelope,
        session=session,
        intent=intent,
        protection=protection,
        target_leg=target_leg,
        target_order=target_order,
        target_outbox=target_outbox,
        now=now,
    )
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="941001",
            quantity=Decimal("3"),
            now=now,
        )
    )
    original_stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    original_stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == original_stop_leg.leg_id
    )
    original_stop_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == original_stop_order.exchange_order_id
    )
    original_stop_leg.state = VenueOrderState.WORKING.value
    original_stop_order.state = VenueOrderState.WORKING.value
    original_stop_order.gate_order_id = "812350"
    original_stop_outbox.state = OutboxState.ACKED.value
    protection.active_stop_exchange_order_id = original_stop_order.exchange_order_id
    protection.pending_stop_exchange_order_id = None
    fill = NormalizedGateFill(
        gate_trade_id="941002",
        quantity=Decimal("1"),
        price=Decimal("110"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
        close_quantity=Decimal("1"),
        settle_currency="USDT",
    )
    result = GateOrderResult.build(
        exchange_order_id=target_order.exchange_order_id,
        client_text=target_order.client_text,
        logical_submission_hash=target_order.logical_submission_hash,
        gate_order_id="812351",
        venue_state=VenueOrderState.PARTIALLY_FILLED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal("1"),
        order_left=Decimal("2"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(fill,),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    replacement_stops = [
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
        and row.leg_id != original_stop_leg.leg_id
    ]
    assert len(replacement_stops) == 1
    assert replacement_stops[0].requested_quantity == Decimal("2")
    assert protection.protected_quantity == Decimal("2")
    assert protection.pending_stop_exchange_order_id is not None


async def test_partial_target_fill_supersedes_unsent_pending_stop_atomically() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    claim = _claim_target_create(
        envelope=envelope,
        session=session,
        intent=intent,
        protection=protection,
        target_leg=target_leg,
        target_order=target_order,
        target_outbox=target_outbox,
        now=now,
    )
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="941101",
            quantity=Decimal("3"),
            now=now,
        )
    )
    pending_stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    pending_stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == pending_stop_leg.leg_id
    )
    pending_stop_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == pending_stop_order.exchange_order_id
    )
    protection.pending_stop_exchange_order_id = pending_stop_order.exchange_order_id
    protection.state = "PENDING_STOP"
    fill = NormalizedGateFill(
        gate_trade_id="941102",
        quantity=Decimal("1"),
        price=Decimal("110"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
        close_quantity=Decimal("1"),
        settle_currency="USDT",
    )
    result = GateOrderResult.build(
        exchange_order_id=target_order.exchange_order_id,
        client_text=target_order.client_text,
        logical_submission_hash=target_order.logical_submission_hash,
        gate_order_id="812451",
        venue_state=VenueOrderState.PARTIALLY_FILLED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal("1"),
        order_left=Decimal("2"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(fill,),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    replacement_stops = [
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
        and row.leg_id != pending_stop_leg.leg_id
    ]
    assert pending_stop_outbox.state == OutboxState.POISON.value
    assert pending_stop_outbox.poison_reason == "superseded_before_send"
    assert pending_stop_order.state == VenueOrderState.CANCELLED.value
    assert len(replacement_stops) == 1
    assert replacement_stops[0].requested_quantity == Decimal("2")
    assert protection.protected_quantity == Decimal("2")
    assert (
        protection.pending_stop_exchange_order_id
        != pending_stop_order.exchange_order_id
    )


async def test_unknown_pending_stop_records_gap_then_rearms_after_working() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        _,
        _,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    pending_stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    pending_stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == pending_stop_leg.leg_id
    )
    pending_stop_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == pending_stop_order.exchange_order_id
    )
    protection.pending_stop_exchange_order_id = pending_stop_order.exchange_order_id
    protection.state = "PENDING_STOP"
    pending_stop_leg.state = "SUBMITTING"
    pending_stop_order.state = "UNKNOWN_IN_FLIGHT"
    pending_stop_outbox.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="941201",
            quantity=Decimal("4"),
            now=now,
        )
    )

    generation = await persistence._persist_protection_plan(
        cast(Any, session),
        intent=intent,
        authoritative_owned=Decimal("4"),
        now=now,
    )

    assert generation == protection.generation
    assert protection.state == "REPLAN_REQUIRED"
    assert protection.protected_quantity == Decimal("4")
    assert (
        protection.pending_stop_exchange_order_id
        == pending_stop_order.exchange_order_id
    )
    assert protection.target_state == "DRAINING"
    assert intent.state == "LATCHED_CRITICAL"
    assert cast(ExecutionControlRow, session.control).state == (
        ExecutionControlState.LATCHED_CRITICAL.value
    )
    assert any(
        isinstance(row, OrderReconciliationRow)
        and row.exchange_order_id == pending_stop_order.exchange_order_id
        for row in session.added
    )
    assert not any(
        isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
        and row.leg_id != pending_stop_leg.leg_id
        for row in session.added
    )

    pending_stop_order.gate_order_id = "812452"
    pending_stop_order.state = VenueOrderState.WORKING.value
    await persistence._activate_pending_stop_if_working(
        cast(Any, session),
        order=pending_stop_order,
        venue_state=VenueOrderState.WORKING,
        now=now + timedelta(seconds=1),
    )

    replacement_stops = [
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
        and row.leg_id != pending_stop_leg.leg_id
    ]
    assert len(replacement_stops) == 1
    assert replacement_stops[0].requested_quantity == Decimal("4")
    assert (
        protection.active_stop_exchange_order_id
        == pending_stop_order.exchange_order_id
    )
    assert protection.pending_stop_exchange_order_id is not None
    assert (
        protection.pending_stop_exchange_order_id
        != pending_stop_order.exchange_order_id
    )
    assert protection.state == "REPLACING"


async def test_initial_target_dust_persists_stop_only_fail_safe() -> None:
    base = _perpetual_envelope()
    preview = replace(
        base.preview,
        targets=(Decimal("110"), Decimal("120"), Decimal("130")),
        venue_target_quantities=base.preview.venue_target_quantities * 3,
        economic_base_target_quantities=(
            base.preview.economic_base_target_quantities * 3
        ),
    )
    envelope = _envelope(preview=preview)
    session = FakeSession(payload=_payload(envelope))
    intent = _intent_row(_intent(envelope))
    session.intent = intent
    session.add(intent)
    control = _execution_control_row(envelope, live_state="LOCKED")
    session.control = control
    session.add(control)

    generation = await persistence._persist_protection_plan(
        cast(Any, session),
        intent=intent,
        authoritative_owned=Decimal("2"),
        now=envelope.preview.created_at,
    )

    protection = next(
        row
        for row in session.added
        if isinstance(row, ProtectionGenerationRow)
    )
    assert generation == 1
    assert [
        row.leg_type
        for row in session.added
        if isinstance(row, OrderLegRow)
    ] == [OrderLegType.STOP.value]
    assert protection.target_revision == 0
    assert protection.target_state == "NONE"
    assert protection.target_sized_quantity == Decimal(0)


async def test_stop_cancel_partial_fill_is_merged_and_reprotected() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        _,
        _,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    stop_gate_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    stop_leg.state = VenueOrderState.WORKING.value
    stop_order.state = VenueOrderState.WORKING.value
    stop_order.gate_order_id = "812353"
    stop_gate_outbox.state = OutboxState.ACKED.value
    protection.active_stop_exchange_order_id = stop_order.exchange_order_id
    protection.pending_stop_exchange_order_id = None
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="942001",
            quantity=Decimal("3"),
            now=now,
        )
    )
    await persistence._enqueue_exact_protection_cancel(
        cast(Any, session),
        intent=intent,
        exchange_order_id=stop_order.exchange_order_id,
        replacement_exchange_order_id=None,
        now=now,
    )
    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    cancel.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    cancel.claim_owner = "stop-cancel-worker"
    cancel.fencing_token = 1
    cancel.claim_until = now + timedelta(seconds=30)
    claim = OutboxClaim(
        cancel.outbox_id,
        cancel.claim_owner,
        cancel.fencing_token,
        cancel.claim_until,
    )
    fill = NormalizedGateFill(
        gate_trade_id="942002",
        quantity=Decimal("1"),
        price=Decimal("89"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
        close_quantity=Decimal("1"),
        settle_currency="USDT",
    )
    result = GateOrderResult.build(
        exchange_order_id=stop_order.exchange_order_id,
        client_text=stop_order.client_text,
        logical_submission_hash=stop_order.logical_submission_hash,
        gate_order_id=stop_order.gate_order_id,
        venue_state=VenueOrderState.PARTIALLY_FILLED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal("1"),
        order_left=Decimal("2"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(fill,),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert cancel.state == OutboxState.ACKED.value
    assert stop_leg.filled_quantity == Decimal("1")
    assert await persistence._authoritative_owned_quantity(
        cast(Any, session),
        intent_id=intent.intent_id,
    ) == Decimal("2")
    assert any(
        isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
        and row.leg_id != stop_leg.leg_id
        and row.requested_quantity == Decimal("2")
        for row in session.added
    )


async def test_stop_cancel_terminal_failure_is_merged_and_rearmed() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        _,
        _,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    stop_gate_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    stop_leg.state = VenueOrderState.WORKING.value
    stop_order.state = VenueOrderState.WORKING.value
    stop_order.gate_order_id = "812354"
    stop_gate_outbox.state = OutboxState.ACKED.value
    protection.active_stop_exchange_order_id = stop_order.exchange_order_id
    protection.pending_stop_exchange_order_id = None
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="942003",
            quantity=Decimal("3"),
            now=now,
        )
    )
    await persistence._enqueue_exact_protection_cancel(
        cast(Any, session),
        intent=intent,
        exchange_order_id=stop_order.exchange_order_id,
        replacement_exchange_order_id=None,
        now=now,
    )
    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    cancel.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    cancel.claim_owner = "stop-cancel-worker"
    cancel.fencing_token = 1
    cancel.claim_until = now + timedelta(seconds=30)
    claim = OutboxClaim(
        cancel.outbox_id,
        cancel.claim_owner,
        cancel.fencing_token,
        cancel.claim_until,
    )
    result = GateOrderResult.build(
        exchange_order_id=stop_order.exchange_order_id,
        client_text=stop_order.client_text,
        logical_submission_hash=stop_order.logical_submission_hash,
        gate_order_id=stop_order.gate_order_id,
        venue_state=VenueOrderState.FAILED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal(0),
        order_left=Decimal("3"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(),
        finish_as="failed",
        disposition=GateOrderDisposition.REJECTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert cancel.state == OutboxState.ACKED.value
    assert stop_order.state == VenueOrderState.FAILED.value
    assert any(
        isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
        and row.leg_id != stop_leg.leg_id
        and row.requested_quantity == Decimal("3")
        for row in session.added
    )
    assert protection.pending_stop_exchange_order_id is not None
    control = cast(ExecutionControlRow, session.control)
    assert control.state == ExecutionControlState.LATCHED_CRITICAL.value
    assert control.reason == "stop_residual_not_closed"
    assert intent.state == "LATCHED_CRITICAL"


async def test_stop_terminal_partial_failure_rearms_and_latches_critical() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        _,
        _,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    stop_order.gate_order_id = "812355"
    protection.pending_stop_exchange_order_id = stop_order.exchange_order_id
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="942004",
            quantity=Decimal("3"),
            now=now,
        )
    )
    fill = NormalizedGateFill(
        gate_trade_id="942005",
        quantity=Decimal("1"),
        price=Decimal("89"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
        close_quantity=Decimal("1"),
        settle_currency="USDT",
    )
    result = GateOrderResult.build(
        exchange_order_id=stop_order.exchange_order_id,
        client_text=stop_order.client_text,
        logical_submission_hash=stop_order.logical_submission_hash,
        gate_order_id=stop_order.gate_order_id,
        venue_state=VenueOrderState.FAILED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal("1"),
        order_left=Decimal("2"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(fill,),
        finish_as="ioc",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await persistence._persist_gate_result(
        cast(Any, session),
        intent=intent,
        order=stop_order,
        leg=stop_leg,
        result=result,
        now=now,
    )

    control = cast(ExecutionControlRow, session.control)
    assert control.state == ExecutionControlState.LATCHED_CRITICAL.value
    assert control.reason == "stop_residual_not_closed"
    assert intent.state == "LATCHED_CRITICAL"
    assert protection.protected_quantity == Decimal("2")
    assert any(
        isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
        and row.leg_id != stop_leg.leg_id
        and row.requested_quantity == Decimal("2")
        for row in session.added
    )


async def test_terminal_pending_stop_clears_pointer() -> None:
    (
        envelope,
        session,
        _,
        protection,
        _,
        _,
        _,
    ) = await _installed_perpetual_target()
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    protection.pending_stop_exchange_order_id = stop_order.exchange_order_id

    await persistence._activate_pending_stop_if_working(
        cast(Any, session),
        order=stop_order,
        venue_state=VenueOrderState.CANCELLED,
        now=envelope.preview.created_at,
    )

    assert protection.pending_stop_exchange_order_id is None


async def test_definitive_target_rejection_pauses_without_revision_churn() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    claim = _claim_target_create(
        envelope=envelope,
        session=session,
        intent=intent,
        protection=protection,
        target_leg=target_leg,
        target_order=target_order,
        target_outbox=target_outbox,
        now=now,
    )
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="940004",
            quantity=Decimal("3"),
            now=now,
        )
    )
    result = GateOrderResult.build(
        exchange_order_id=target_order.exchange_order_id,
        client_text=target_order.client_text,
        logical_submission_hash=target_order.logical_submission_hash,
        gate_order_id=None,
        venue_state=GateVenueState.FAILED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal(0),
        order_left=Decimal("3"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).reject_definitively(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert target_outbox.state == OutboxState.ACKED.value
    assert target_order.state == VenueOrderState.FAILED.value
    assert not any(
        isinstance(row, OrderReconciliationRow)
        and row.exchange_order_id == target_order.exchange_order_id
        for row in session.added
    )
    assert intent.state == "PAUSED"
    assert protection.target_revision == 1
    assert protection.target_state == "DRAINING"
    assert protection.target_sized_quantity == Decimal("3")
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_legacy_spot_drain_closes_without_recreating_target() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    intent.market_type = MarketType.SPOT.value
    protection.target_state = "DRAINING"
    target_leg.state = VenueOrderState.CANCELLED.value
    target_order.state = VenueOrderState.CANCELLED.value
    target_order.terminal_at = now
    session.add(_complete_reconciliation(target_order, now=now))
    cancel = OutboxMessage.pending(
        outbox_id=str(uuid5(NAMESPACE_URL, "money-pipe:test:legacy-spot-cancel")),
        intent_id=intent.intent_id,
        idempotency_key="legacy-spot-target-cancel",
        kind=OutboxKind.GATE_CANCEL,
        payload_ref=envelope.payload_ref,
        exposure_increasing=False,
        authority=envelope.authority,
        created_at=now,
        next_retry_at=now,
        exchange_order_id=target_order.exchange_order_id,
    )
    cancel = persistence._outbox_row(cancel)
    cancel.state = OutboxState.ACKED.value
    session.add(cancel)

    advanced = await persistence._advance_target_replacement_if_safe(
        cast(Any, session),
        intent=intent,
        protection=protection,
        envelope=envelope,
        now=now,
    )

    assert advanced is True
    assert protection.target_state == "CLOSED"
    assert protection.target_sized_quantity == Decimal(0)
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_dispatcher_poll_resumes_legacy_spot_drain_after_restart() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        _,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    intent.market_type = MarketType.SPOT.value
    protection.target_state = "DRAINING"
    repository = SqlAlchemyOutboxRepository(cast(Any, FakeSessionFactory(session)))

    await repository.claim_next(
        "restart-worker",
        now=now,
        lease=timedelta(seconds=30),
    )

    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
        and row.exchange_order_id == target_order.exchange_order_id
    )
    assert protection.target_state == "DRAINING"
    cancel.state = OutboxState.ACKED.value
    target_leg.state = VenueOrderState.CANCELLED.value
    target_order.state = VenueOrderState.CANCELLED.value
    target_order.terminal_at = now
    session.add(_complete_reconciliation(target_order, now=now))

    await repository.claim_next(
        "restart-worker",
        now=now + timedelta(seconds=1),
        lease=timedelta(seconds=30),
    )

    assert protection.target_state == "CLOSED"
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_stop_rejection_latches_account_and_preserves_protection_lane() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        _,
        _,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    stop_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    reservation = _active_reservation(envelope, state="SUBMITTED")
    reservation.intent_id = intent.intent_id
    session.reservation = reservation
    session.add(reservation)
    intent.state = "WORKING"
    protection.pending_stop_exchange_order_id = stop_order.exchange_order_id
    protection.state = "PENDING_STOP"
    stop_leg.state = "SUBMITTING"
    stop_order.state = "UNKNOWN_IN_FLIGHT"
    stop_outbox.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    stop_outbox.claim_owner = "stop-worker"
    stop_outbox.fencing_token = 1
    stop_outbox.claim_until = now + timedelta(seconds=30)
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="943001",
            quantity=Decimal("3"),
            now=now,
        )
    )
    exposure = persistence._outbox_row(
        OutboxMessage.pending(
            outbox_id=str(uuid5(NAMESPACE_URL, "money-pipe:test:blocked-entry")),
            intent_id=intent.intent_id,
            idempotency_key="blocked-entry-after-stop-rejection",
            kind=OutboxKind.GATE_ORDER,
            payload_ref=envelope.payload_ref,
            exposure_increasing=True,
            authority=envelope.authority,
            created_at=now,
            next_retry_at=now,
            submission_sequence=99,
        )
    )
    session.add(exposure)
    claim = OutboxClaim(
        stop_outbox.outbox_id,
        stop_outbox.claim_owner,
        stop_outbox.fencing_token,
        stop_outbox.claim_until,
    )
    result = GateOrderResult.build(
        exchange_order_id=stop_order.exchange_order_id,
        client_text=stop_order.client_text,
        logical_submission_hash=stop_order.logical_submission_hash,
        gate_order_id=None,
        venue_state=GateVenueState.FAILED,
        requested_quantity=stop_order.requested_venue_quantity,
        cumulative_fill=Decimal(0),
        order_left=stop_order.requested_venue_quantity,
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).reject_definitively(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    control = cast(ExecutionControlRow, session.control)
    assert control.state == ExecutionControlState.LATCHED_CRITICAL.value
    assert control.reason == "stop_order_rejected"
    assert intent.state == "LATCHED_CRITICAL"
    assert exposure.state == OutboxState.POISON.value
    assert target_outbox.state == OutboxState.ACKED.value
    incidents = [
        row for row in session.added if isinstance(row, ExecutionIncidentRow)
    ]
    assert [row.reason for row in incidents] == ["stop_order_rejected"]
    assert control.incident_epoch == 1


async def test_pre_send_stop_poison_rearms_and_drains_targets_under_latch() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    stop_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    reservation = _active_reservation(envelope, state="SUBMITTED")
    reservation.intent_id = intent.intent_id
    session.reservation = reservation
    session.add(reservation)
    intent.state = "WORKING"
    protection.pending_stop_exchange_order_id = stop_order.exchange_order_id
    protection.state = "PENDING_STOP"
    stop_leg.state = "SUBMITTING"
    stop_order.state = "UNKNOWN_IN_FLIGHT"
    stop_outbox.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    stop_outbox.claim_owner = "stop-worker"
    stop_outbox.fencing_token = 1
    stop_outbox.claim_until = now + timedelta(seconds=30)
    target_leg.state = "PLANNED"
    target_order.state = "CREATED"
    target_order.gate_order_id = None
    target_outbox.state = OutboxState.PENDING.value
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="943101",
            quantity=Decimal("3"),
            now=now,
        )
    )
    claim = OutboxClaim(
        stop_outbox.outbox_id,
        stop_outbox.claim_owner,
        stop_outbox.fencing_token,
        stop_outbox.claim_until,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).poison_unknown_in_flight(
        claim,
        reason="pre_send_account_unavailable",
        now=now,
    )

    replacement_stops = [
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
        and row.leg_id != stop_leg.leg_id
    ]
    control = cast(ExecutionControlRow, session.control)
    assert stop_outbox.state == OutboxState.POISON.value
    assert stop_outbox.poison_reason == "stop_superseded_before_send"
    assert stop_order.finish_as == "pre_send_account_unavailable"
    assert len(replacement_stops) == 1
    assert replacement_stops[0].requested_quantity == Decimal("3")
    assert protection.pending_stop_exchange_order_id is not None
    assert protection.pending_stop_exchange_order_id != stop_order.exchange_order_id
    assert protection.target_state == "DRAINING"
    assert target_outbox.state == OutboxState.POISON.value
    assert target_outbox.poison_reason == "target_revision_superseded"
    assert intent.state == "LATCHED_CRITICAL"
    assert control.state == ExecutionControlState.LATCHED_CRITICAL.value
    assert control.reason == "stop_pre_send_poisoned"
    assert reservation.state == "SUBMITTED"


async def test_negative_owned_ledger_latches_critical_without_clamping() -> None:
    (
        envelope,
        session,
        intent,
        protection,
        target_leg,
        target_order,
        target_outbox,
    ) = await _installed_perpetual_target()
    now = envelope.preview.created_at + timedelta(seconds=1)
    claim = _claim_target_create(
        envelope=envelope,
        session=session,
        intent=intent,
        protection=protection,
        target_leg=target_leg,
        target_order=target_order,
        target_outbox=target_outbox,
        now=now,
    )
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="950001",
            quantity=Decimal("1"),
            now=now,
        )
    )
    fill = NormalizedGateFill(
        gate_trade_id="950002",
        quantity=Decimal("2"),
        price=Decimal("110"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
        close_quantity=Decimal("2"),
        settle_currency="USDT",
    )
    result = GateOrderResult.build(
        exchange_order_id=target_order.exchange_order_id,
        client_text=target_order.client_text,
        logical_submission_hash=target_order.logical_submission_hash,
        gate_order_id="812352",
        venue_state=VenueOrderState.PARTIALLY_FILLED,
        requested_quantity=Decimal("3"),
        cumulative_fill=Decimal("2"),
        order_left=Decimal("1"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(fill,),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    ).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert await persistence._authoritative_owned_quantity(
        cast(Any, session),
        intent_id=intent.intent_id,
    ) == Decimal("-1")
    control = cast(ExecutionControlRow, session.control)
    assert control.state == ExecutionControlState.LATCHED_CRITICAL.value
    assert control.reason == "negative_owned_quantity"
    assert intent.state == "LATCHED_CRITICAL"


async def test_protection_send_fence_caps_close_to_current_owned_quantity() -> None:
    (
        envelope,
        session,
        intent,
        _,
        _,
        _,
        _,
    ) = await _installed_perpetual_target()
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    stop_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="960001",
            quantity=Decimal("2"),
            now=envelope.preview.created_at,
        )
    )

    assert not await persistence._protection_send_fence_allows(
        cast(Any, session),
        stop_outbox,
    )
    stop_order.requested_venue_quantity = Decimal("2")
    stop_leg.requested_quantity = Decimal("2")
    assert await persistence._protection_send_fence_allows(
        cast(Any, session),
        stop_outbox,
    )
    stop_order.action = "OPEN"
    assert not await persistence._protection_send_fence_allows(
        cast(Any, session),
        stop_outbox,
    )


async def test_target_send_fence_requires_current_authoritative_working_stop() -> None:
    (
        envelope,
        session,
        _,
        protection,
        _,
        _,
        target_outbox,
    ) = await _installed_perpetual_target()
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )

    assert not await persistence._target_send_fence_allows(
        cast(Any, session),
        target_outbox,
    )
    protection.active_stop_exchange_order_id = stop_order.exchange_order_id
    assert not await persistence._target_send_fence_allows(
        cast(Any, session),
        target_outbox,
    )
    stop_order.gate_order_id = "812460"
    stop_order.state = VenueOrderState.WORKING.value
    assert await persistence._target_send_fence_allows(
        cast(Any, session),
        target_outbox,
    )


async def test_perpetual_stop_and_targets_share_reduce_only_owned_cap() -> None:
    (
        envelope,
        session,
        intent,
        _,
        target_leg,
        target_order,
        target_outbox,
    ) = await _installed_perpetual_target()
    stop_leg = next(
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.STOP.value
    )
    stop_order = next(
        row
        for row in session.added
        if isinstance(row, ExchangeOrderRow)
        and row.leg_id == stop_leg.leg_id
    )
    stop_outbox = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.exchange_order_id == stop_order.exchange_order_id
    )
    session.add(
        _owned(
            intent_id=intent.intent_id,
            source_kind="FILL",
            source_id="960002",
            quantity=Decimal("3"),
            now=envelope.preview.created_at,
        )
    )

    assert stop_order.action == "CLOSE"
    assert target_order.action == "CLOSE"
    assert stop_leg.requested_quantity == Decimal("3")
    assert target_leg.requested_quantity == Decimal("3")
    assert await persistence._protection_send_fence_allows(
        cast(Any, session),
        stop_outbox,
    )
    assert await persistence._protection_send_fence_allows(
        cast(Any, session),
        target_outbox,
    )
