"""Durable manual payload and account-wide reservation persistence contracts."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import NAMESPACE_URL, uuid5

import pytest
from tests.unit.execution.test_pre_send import _envelope

from money_pipe.execution.authority import OrderAuthorityError, _mint_order_authority
from money_pipe.execution.dispatcher import SendResult
from money_pipe.execution.gate_result import (
    GateOrderDisposition,
    GateOrderResult,
    GateVenueState,
    NormalizedGateFill,
)
from money_pipe.execution.gate_sender import build_manual_gate_plan
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    OutboxClaim,
    OutboxKind,
    OutboxMessage,
    OutboxState,
)
from money_pipe.execution.pre_send import ManualPreSendEnvelope
from money_pipe.persistence.models import (
    AuditEventRow,
    ExchangeOrderRow,
    ExchangeOrderUpdateRow,
    ExecutionControlRow,
    ExecutionIncidentRow,
    ExitAttemptRow,
    FillRow,
    ManualOrderPayloadRow,
    OrderIntentRow,
    OrderLegRow,
    OrderReconciliationRow,
    OutboxMessageRow,
    OwnedQuantityLedgerRow,
    ProtectionGenerationRow,
    RiskReservationRow,
)
from money_pipe.persistence.repository import (
    OrderIntentRecord,
    PersistenceContractError,
    SqlAlchemyOutboxRepository,
    SqlAlchemyPreSendPayloadStore,
    SqlAlchemyReservationValidator,
    UnitOfWork,
    _intent_row,
    _persist_gate_result,
    _poison_pending_account_exposure,
    validate_intent_outbox_envelope,
)

pytestmark = pytest.mark.unit


class FakeTransaction:
    def __init__(self) -> None:
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> None:
        self.entered = True

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        self.exited = True


class FakeSession:
    def __init__(
        self,
        *,
        active: tuple[RiskReservationRow, ...] = (),
        payload: ManualOrderPayloadRow | None = None,
        reservation: RiskReservationRow | None = None,
        intent: OrderIntentRow | None = None,
        outbox: OutboxMessageRow | None = None,
        control: ExecutionControlRow | None = None,
        incident: ExecutionIncidentRow | None = None,
    ) -> None:
        self.active = active
        self.payload = payload
        self.reservation = reservation
        self.intent = intent
        self.outbox = outbox
        self.control = control
        self.incident = incident
        self.added: list[object] = []
        self.executed: list[object] = []
        self.scalar_statements: list[object] = []
        self.get_calls: list[tuple[type[object], str, bool]] = []
        self.transaction = FakeTransaction()

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        return None

    def begin(self) -> FakeTransaction:
        return self.transaction

    def add(self, value: object) -> None:
        self.added.append(value)

    async def execute(self, statement: object) -> None:
        self.executed.append(statement)

    async def scalars(self, statement: object) -> tuple[object, ...]:
        self.scalar_statements.append(statement)
        rendered = str(statement)
        if "FROM fill" in rendered:
            return tuple(row for row in self.added if isinstance(row, FillRow))
        if "FROM outbox_message" in rendered:
            return tuple(row for row in self.added if isinstance(row, OutboxMessageRow))
        if "FROM exchange_order" in rendered:
            return tuple(row for row in self.added if isinstance(row, ExchangeOrderRow))
        if "FROM order_leg" in rendered:
            return tuple(row for row in self.added if isinstance(row, OrderLegRow))
        if "FROM owned_quantity_ledger" in rendered:
            return tuple(
                row for row in self.added if isinstance(row, OwnedQuantityLedgerRow)
            )
        if "FROM exit_attempt" in rendered:
            return tuple(row for row in self.added if isinstance(row, ExitAttemptRow))
        if "FROM audit_event" in rendered:
            return tuple(row for row in self.added if isinstance(row, AuditEventRow))
        return self.active

    async def scalar(self, statement: object) -> object | None:
        self.scalar_statements.append(statement)
        rendered = str(statement)
        if "manual_order_payload" in rendered:
            return self.payload or self._added(ManualOrderPayloadRow)
        if "execution_incident" in rendered:
            return self.incident or self._added(ExecutionIncidentRow)
        if "execution_control" in rendered:
            return self.control or self._added(ExecutionControlRow)
        if "risk_reservation" in rendered:
            return self.reservation or self._added(RiskReservationRow)
        if "order_intent" in rendered:
            return self.intent or self._added(OrderIntentRow)
        if "outbox_message" in rendered:
            return self.outbox or self._added(OutboxMessageRow)
        if "exchange_order_update" in rendered:
            return self._added(ExchangeOrderUpdateRow)
        if "protection_generation" in rendered:
            return self._added(ProtectionGenerationRow)
        if "audit_event" in rendered:
            events = [row for row in self.added if isinstance(row, AuditEventRow)]
            return events[-1] if events else None
        if "FROM fill" in rendered:
            return self._added(FillRow)
        raise AssertionError("unexpected scalar statement")

    async def get(
        self,
        model: type[object],
        key: str,
        *,
        with_for_update: bool = False,
    ) -> object | None:
        self.get_calls.append((model, key, with_for_update))
        if model is ManualOrderPayloadRow:
            return self.payload or self._added(ManualOrderPayloadRow)
        if model is RiskReservationRow:
            return self.reservation or self._added(RiskReservationRow)
        if model is OrderIntentRow:
            return self.intent or self._added(OrderIntentRow)
        if model is OutboxMessageRow:
            if self.outbox is not None and self.outbox.outbox_id == key:
                return self.outbox
            return self._added_by_key(OutboxMessageRow, "outbox_id", key)
        if model is ExecutionControlRow:
            return self.control or self._added_by_key(
                ExecutionControlRow,
                "execution_control_id",
                key,
            )
        if model is ExchangeOrderRow:
            return self._added_by_key(ExchangeOrderRow, "exchange_order_id", key)
        if model is OrderLegRow:
            return self._added_by_key(OrderLegRow, "leg_id", key)
        if model is OrderReconciliationRow:
            return self._added_by_key(
                OrderReconciliationRow,
                "exchange_order_id",
                key,
            )
        if model is ProtectionGenerationRow:
            return self._added_by_key(
                ProtectionGenerationRow,
                "protection_generation_id",
                key,
            )
        raise AssertionError("unexpected model")

    async def flush(self) -> None:
        return None

    def _added(self, model: type[object]) -> object | None:
        return next((row for row in self.added if isinstance(row, model)), None)

    def _added_by_key(
        self,
        model: type[object],
        attribute: str,
        key: str,
    ) -> object | None:
        return next(
            (
                row
                for row in self.added
                if isinstance(row, model) and getattr(row, attribute) == key
            ),
            None,
        )


class FakeSessionFactory:
    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.calls = 0

    def __call__(self) -> FakeSession:
        self.calls += 1
        return self.session


def _intent(envelope: ManualPreSendEnvelope) -> OrderIntentRecord:
    return OrderIntentRecord(
        intent_id=envelope.intent_id,
        correlation_id="018f1e2d-3c4b-7a69-c001-000000000001",
        source_type="MANUAL",
        environment=envelope.environment.value,
        hashed_account=envelope.hashed_account,
        market_type=envelope.market.value,
        symbol=envelope.symbol,
        base_asset=envelope.base_asset,
        direction=envelope.direction.value,
        budget_usdt=str(envelope.preview.budget),
        planned_loss=str(
            max(
                envelope.risk_request.planned_loss,
                envelope.risk_request.gap_stressed_loss,
            )
        ),
        risk_policy_id="018f1e2d-3c4b-7a69-c002-000000000001",
        execution_attestation_id=envelope.authority.execution_attestation_id,
        live_epoch=envelope.authority.live_epoch,
        risk_policy_epoch=envelope.authority.risk_policy_epoch,
        created_at=envelope.preview.created_at,
    )


def _message(envelope: ManualPreSendEnvelope) -> OutboxMessage:
    return OutboxMessage.pending(
        outbox_id="018f1e2d-3c4b-7a69-c003-000000000001",
        intent_id=envelope.intent_id,
        idempotency_key="manual-durable-uow-1",
        kind=OutboxKind.GATE_ORDER,
        payload_ref=envelope.payload_ref,
        exposure_increasing=True,
        authority=envelope.authority,
        created_at=envelope.preview.created_at,
        next_retry_at=envelope.preview.created_at,
    )


def _plan_messages(envelope: ManualPreSendEnvelope) -> tuple[OutboxMessage, ...]:
    plan = build_manual_gate_plan(envelope)
    return tuple(
        OutboxMessage.pending(
            outbox_id=f"018f1e2d-3c4b-7a69-c013-{index + 1:012d}",
            intent_id=envelope.intent_id,
            idempotency_key=f"manual-durable-uow-{index}",
            kind=OutboxKind.GATE_ORDER,
            payload_ref=envelope.payload_ref,
            exposure_increasing=True,
            authority=envelope.authority,
            created_at=envelope.preview.created_at,
            next_retry_at=envelope.preview.created_at,
            exchange_order_id=str(
                uuid5(
                    NAMESPACE_URL,
                    "money-pipe:manual-exchange-order:" + leg.identity.full_hash,
                )
            ),
            submission_sequence=index,
        )
        for index, leg in enumerate(plan.legs)
    )


def _accepted_gate_result(
    envelope: ManualPreSendEnvelope,
    *,
    index: int = 0,
) -> GateOrderResult:
    gate_leg = build_manual_gate_plan(envelope).legs[index]
    submission = gate_leg.identity.submission
    fill = NormalizedGateFill(
        gate_trade_id=str(910_000 + index),
        quantity=submission.quantized_quantity,
        price=submission.quantized_price or Decimal("1"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
    )
    return GateOrderResult.build(
        exchange_order_id=str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:manual-exchange-order:" + gate_leg.identity.full_hash,
            )
        ),
        client_text=gate_leg.identity.client_text,
        logical_submission_hash=gate_leg.identity.full_hash,
        gate_order_id=str(810_000 + index),
        venue_state=GateVenueState.RECONCILED,
        requested_quantity=submission.quantized_quantity,
        cumulative_fill=submission.quantized_quantity,
        order_left=Decimal(0),
        fills=(fill,),
        finish_as="filled",
        disposition=GateOrderDisposition.ACCEPTED,
    )


def _rejected_gate_result(
    envelope: ManualPreSendEnvelope,
    *,
    index: int = 0,
) -> GateOrderResult:
    gate_leg = build_manual_gate_plan(envelope).legs[index]
    submission = gate_leg.identity.submission
    return GateOrderResult.build(
        exchange_order_id=str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:manual-exchange-order:" + gate_leg.identity.full_hash,
            )
        ),
        client_text=gate_leg.identity.client_text,
        logical_submission_hash=gate_leg.identity.full_hash,
        gate_order_id=None,
        venue_state=GateVenueState.HTTP_REJECTED,
        requested_quantity=submission.quantized_quantity,
        cumulative_fill=Decimal(0),
        order_left=submission.quantized_quantity,
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )


def _open_gate_result(
    envelope: ManualPreSendEnvelope,
    *,
    index: int,
) -> GateOrderResult:
    gate_leg = build_manual_gate_plan(envelope).legs[index]
    submission = gate_leg.identity.submission
    return GateOrderResult.build(
        exchange_order_id=str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:manual-exchange-order:" + gate_leg.identity.full_hash,
            )
        ),
        client_text=gate_leg.identity.client_text,
        logical_submission_hash=gate_leg.identity.full_hash,
        gate_order_id=str(820_000 + index),
        venue_state=GateVenueState.ORDER_OPEN,
        requested_quantity=submission.quantized_quantity,
        cumulative_fill=Decimal(0),
        order_left=submission.quantized_quantity,
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )


def _active_reservation(
    envelope: ManualPreSendEnvelope,
    *,
    spot_budget: Decimal = Decimal("100"),
    state: str = "ACTIVE",
) -> RiskReservationRow:
    request = envelope.risk_request
    return RiskReservationRow(
        reservation_id="018f1e2d-3c4b-7a69-c004-000000000001",
        intent_id="018f1e2d-3c4b-7a69-c005-000000000001",
        preview_id="018f1e2d-3c4b-7a69-c006-000000000001",
        environment=envelope.environment.value,
        hashed_account=envelope.hashed_account,
        market_type=envelope.market.value,
        owner_key="OTHER",
        planned_loss=request.planned_loss,
        gap_stressed_loss=request.gap_stressed_loss,
        spot_budget=spot_budget,
        futures_margin=request.futures_margin,
        futures_notional=request.futures_notional,
        leverage=request.leverage,
        state=state,
        created_at=envelope.preview.created_at,
        released_at=None,
    )


def _payload(envelope: ManualPreSendEnvelope) -> ManualOrderPayloadRow:
    return ManualOrderPayloadRow(
        payload_ref=envelope.payload_ref,
        intent_id=envelope.intent_id,
        payload_hash=envelope.payload_hash,
        canonical_payload=envelope.to_canonical_bytes(),
        created_at=envelope.preview.created_at,
    )


async def _unknown_send_fence_rows() -> tuple[
    ManualPreSendEnvelope,
    FakeSession,
    FakeSessionFactory,
    OrderIntentRow,
    OutboxMessageRow,
    RiskReservationRow,
    OutboxClaim,
]:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent_row = cast(OrderIntentRow, session._added(OrderIntentRow))
    outbox_row = cast(OutboxMessageRow, session._added(OutboxMessageRow))
    reservation_row = cast(RiskReservationRow, session._added(RiskReservationRow))
    outbox_row.state = "UNKNOWN_IN_FLIGHT"
    outbox_row.claim_owner = "worker-a"
    outbox_row.fencing_token = 1
    outbox_row.claim_until = envelope.preview.created_at + timedelta(seconds=30)
    outbox_row.fixed_request_expiry = envelope.preview.created_at + timedelta(seconds=20)
    claim = OutboxClaim(
        outbox_id=outbox_row.outbox_id,
        claim_owner="worker-a",
        fencing_token=1,
        claim_until=outbox_row.claim_until,
    )
    return (
        envelope,
        session,
        factory,
        intent_row,
        outbox_row,
        reservation_row,
        claim,
    )


async def test_uow_locks_account_and_adds_intent_payload_reservation_outbox_atomically() -> None:
    envelope = _envelope()
    session = FakeSession()
    sessions = FakeSessionFactory(session)
    unit_of_work = UnitOfWork(cast(Any, sessions))

    await unit_of_work.save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )

    assert session.transaction.entered is True
    assert session.transaction.exited is True
    assert [type(row) for row in session.added] == [
        ExecutionControlRow,
        OrderIntentRow,
        ManualOrderPayloadRow,
        RiskReservationRow,
        OrderLegRow,
        ExchangeOrderRow,
        OutboxMessageRow,
        OrderLegRow,
        ExchangeOrderRow,
        OutboxMessageRow,
    ]
    payload = cast(ManualOrderPayloadRow, session.added[2])
    assert payload.payload_ref == envelope.payload_ref
    assert payload.canonical_payload == envelope.to_canonical_bytes()
    assert payload.payload_hash == envelope.payload_hash
    reservation = cast(RiskReservationRow, session.added[3])
    assert reservation.reservation_id == envelope.reservation_id
    assert reservation.preview_id == envelope.preview_id
    assert reservation.state == "ACTIVE"
    assert reservation.spot_budget == envelope.risk_request.spot_budget
    assert len(session.executed) == 1
    assert "pg_advisory_xact_lock" in str(session.executed[0])
    assert len(session.scalar_statements) == 2
    assert "risk_reservation" in str(session.scalar_statements[0])
    assert "FOR UPDATE" in str(session.scalar_statements[0])
    assert "execution_control" in str(session.scalar_statements[1])
    assert "FOR UPDATE" in str(session.scalar_statements[1])


async def test_uow_persists_every_entry_leg_order_and_outbox_in_one_transaction() -> None:
    envelope = _envelope()
    messages = _plan_messages(envelope)
    plan = build_manual_gate_plan(envelope)
    session = FakeSession()

    await UnitOfWork(cast(Any, FakeSessionFactory(session))).save_intent_with_outbox(
        _intent(envelope),
        messages,
        envelope,
        capability=_mint_order_authority(),
    )

    assert len(messages) == len(plan.legs) == 2
    assert [type(row) for row in session.added] == [
        ExecutionControlRow,
        OrderIntentRow,
        ManualOrderPayloadRow,
        RiskReservationRow,
        OrderLegRow,
        ExchangeOrderRow,
        OutboxMessageRow,
        OrderLegRow,
        ExchangeOrderRow,
        OutboxMessageRow,
    ]
    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    orders = [row for row in session.added if isinstance(row, ExchangeOrderRow)]
    outboxes = [row for row in session.added if isinstance(row, OutboxMessageRow)]
    assert [row.leg_index for row in legs] == [0, 1]
    assert all(row.state == "PLANNED" for row in legs)
    assert [row.exchange_order_id for row in orders] == [
        str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:manual-exchange-order:" + leg.identity.full_hash,
            )
        )
        for leg in plan.legs
    ]
    assert [row.leg_id for row in legs] == [
        str(uuid5(NAMESPACE_URL, "money-pipe:manual-leg:" + leg.identity.full_hash))
        for leg in plan.legs
    ]
    assert [row.client_text for row in orders] == [
        leg.identity.client_text for leg in plan.legs
    ]
    assert [row.logical_submission_hash for row in orders] == [
        leg.identity.full_hash for leg in plan.legs
    ]
    assert [row.logical_submission_bytes for row in orders] == [
        leg.identity.canonical_bytes for leg in plan.legs
    ]
    assert all(row.state == "CREATED" for row in orders)
    assert [row.exchange_order_id for row in outboxes] == [
        row.exchange_order_id for row in orders
    ]
    assert [row.submission_sequence for row in outboxes] == [0, 1]


async def test_uow_rejects_incomplete_or_reordered_manual_plan_before_database_io() -> None:
    envelope = _envelope()
    messages = _plan_messages(envelope)
    sessions = FakeSessionFactory(FakeSession())
    unit_of_work = UnitOfWork(cast(Any, sessions))

    for invalid in (messages[:1], tuple(reversed(messages))):
        with pytest.raises(PersistenceContractError, match="complete_ordered_gate_plan_required"):
            await unit_of_work.save_intent_with_outbox(
                _intent(envelope),
                invalid,
                envelope,
                capability=_mint_order_authority(),
            )

    assert sessions.calls == 0


async def test_sql_claim_query_blocks_any_nonacked_lower_submission() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )

    claim = await SqlAlchemyOutboxRepository(cast(Any, factory)).claim_next(
        "worker-a",
        now=envelope.preview.created_at,
        lease=timedelta(seconds=30),
    )

    assert claim is not None
    rendered = str(session.scalar_statements[-1])
    assert "EXISTS" in rendered
    assert "submission_sequence" in rendered
    assert "state !=" in rendered
    assert "kind =" in rendered


async def test_sql_prepare_records_request_window_and_linked_submission_states() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent = cast(OrderIntentRow, session._added(OrderIntentRow))
    leg = cast(OrderLegRow, session._added(OrderLegRow))
    order = cast(ExchangeOrderRow, session._added(ExchangeOrderRow))
    outbox = cast(OutboxMessageRow, session._added(OutboxMessageRow))
    outbox.state = "CLAIMED"
    outbox.claim_owner = "worker-a"
    outbox.fencing_token = 1
    outbox.claim_until = envelope.preview.created_at + timedelta(seconds=30)
    claim = OutboxClaim(outbox.outbox_id, "worker-a", 1, outbox.claim_until)

    prepared = await SqlAlchemyOutboxRepository(cast(Any, factory)).prepare_unknown_in_flight(
        claim,
        current_authority=envelope.authority,
        now=envelope.preview.created_at,
        fixed_request_expiry=envelope.preview.created_at + timedelta(seconds=20),
    )

    assert prepared is not None
    assert prepared.request_started_at == envelope.preview.created_at
    assert outbox.request_started_at == envelope.preview.created_at
    assert outbox.state == "UNKNOWN_IN_FLIGHT"
    assert intent.state == "SUBMITTING"
    assert leg.state == "SUBMITTING"
    assert order.state == "UNKNOWN_IN_FLIGHT"


async def test_sql_acknowledge_atomically_persists_exact_gate_result_and_fill() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent = cast(OrderIntentRow, session._added(OrderIntentRow))
    reservation = cast(RiskReservationRow, session._added(RiskReservationRow))
    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    orders = [row for row in session.added if isinstance(row, ExchangeOrderRow)]
    outboxes = [row for row in session.added if isinstance(row, OutboxMessageRow)]
    current_leg, current_order, current_outbox = legs[0], orders[0], outboxes[0]
    now = envelope.preview.created_at + timedelta(seconds=1)
    intent.state = "SUBMITTING"
    current_leg.state = "SUBMITTING"
    current_order.state = "UNKNOWN_IN_FLIGHT"
    current_outbox.state = "UNKNOWN_IN_FLIGHT"
    current_outbox.claim_owner = "worker-a"
    current_outbox.fencing_token = 1
    current_outbox.claim_until = now + timedelta(seconds=30)
    claim = OutboxClaim(current_outbox.outbox_id, "worker-a", 1, current_outbox.claim_until)
    result = _accepted_gate_result(envelope)

    await SqlAlchemyOutboxRepository(cast(Any, factory)).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert current_outbox.state == "ACKED"
    assert current_outbox.acked_at == now
    assert current_outbox.external_reference == result.result_hash
    assert current_order.gate_order_id == result.gate_order_id
    assert current_order.state == "FILLED"
    assert current_order.version == 1
    assert current_leg.state == "FILLED"
    assert current_leg.filled_quantity == result.cumulative_fill
    assert current_leg.owned_quantity == result.cumulative_fill
    assert intent.state == "PARTIALLY_FILLED"
    assert reservation.state == "SUBMITTED"
    updates = [row for row in session.added if isinstance(row, ExchangeOrderUpdateRow)]
    fills = [row for row in session.added if isinstance(row, FillRow)]
    assert len(updates) == 1
    assert updates[0].exchange_order_id == current_order.exchange_order_id
    assert updates[0].exchange_update_id == result.result_hash
    assert updates[0].exchange_version == 1
    assert updates[0].state == result.venue_state.value
    assert updates[0].cumulative_fill == result.cumulative_fill
    assert len(fills) == 1
    assert fills[0].gate_trade_id == result.fills[0].gate_trade_id
    assert fills[0].exchange_order_id == current_order.exchange_order_id
    assert fills[0].quantity == result.fills[0].quantity
    assert fills[0].price == result.fills[0].price
    assert fills[0].fee_amount == result.fills[0].fee_amount
    assert fills[0].fee_currency == result.fills[0].fee_currency
    assert fills[0].event_at == datetime.fromtimestamp(1784246400.125, tz=UTC)
    ledgers = [
        row for row in session.added if isinstance(row, OwnedQuantityLedgerRow)
    ]
    protection = cast(
        ProtectionGenerationRow,
        session._added(ProtectionGenerationRow),
    )
    attempts = [row for row in session.added if isinstance(row, ExitAttemptRow)]
    protection_outboxes = [
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow) and not row.exposure_increasing
    ]
    audit_types = [
        row.event_type
        for row in session.added
        if isinstance(row, AuditEventRow)
    ]
    assert [(row.source_kind, row.source_id, row.signed_quantity) for row in ledgers] == [
        ("FILL", result.fill_ids[0], result.cumulative_fill)
    ]
    assert protection.generation == 1
    assert protection.protected_quantity == result.cumulative_fill
    assert protection.pending_stop_exchange_order_id is not None
    assert protection.active_stop_exchange_order_id is None
    assert len(attempts) == 1
    assert attempts[0].sequence == 0
    assert attempts[0].quantity_unit == "BASE_ASSET"
    assert not attempts[0].reduce_only
    assert protection_outboxes
    assert all(row.kind == OutboxKind.GATE_ORDER.value for row in protection_outboxes)
    assert audit_types == [
        "gate.result.reconciled",
        "fill.observed",
        "protection.generation.changed",
    ]

    counts_before_replay = {
        model: len([row for row in session.added if isinstance(row, model)])
        for model in (
            ExchangeOrderUpdateRow,
            FillRow,
            OwnedQuantityLedgerRow,
            ProtectionGenerationRow,
            ExitAttemptRow,
            AuditEventRow,
        )
    }
    replay = await _persist_gate_result(
        cast(Any, session),
        intent=intent,
        order=current_order,
        leg=current_leg,
        result=result,
        now=now + timedelta(seconds=1),
    )

    assert replay.new_fill_ids == ()
    assert replay.protection_generation == 1
    assert {
        model: len([row for row in session.added if isinstance(row, model)])
        for model in counts_before_replay
    } == counts_before_replay


async def test_sql_acknowledge_rejects_unbound_gate_result_before_mutation() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    outbox = next(row for row in session.added if isinstance(row, OutboxMessageRow))
    outbox.state = "UNKNOWN_IN_FLIGHT"
    outbox.claim_owner = "worker-a"
    outbox.fencing_token = 1
    outbox.claim_until = envelope.preview.created_at + timedelta(seconds=30)
    claim = OutboxClaim(outbox.outbox_id, "worker-a", 1, outbox.claim_until)
    gate_result = _accepted_gate_result(envelope, index=1)

    with pytest.raises(PersistenceContractError, match="gate_result_binding_mismatch"):
        await SqlAlchemyOutboxRepository(cast(Any, factory)).acknowledge(
            claim,
            SendResult(gate_result.result_hash, gate_result),
            now=envelope.preview.created_at + timedelta(seconds=1),
        )

    assert outbox.state == "UNKNOWN_IN_FLIGHT"
    assert not any(isinstance(row, ExchangeOrderUpdateRow | FillRow) for row in session.added)


async def test_sql_acknowledge_preserves_aggregate_partial_fill_for_later_open_leg() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent = cast(OrderIntentRow, session._added(OrderIntentRow))
    reservation = cast(RiskReservationRow, session._added(RiskReservationRow))
    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    orders = [row for row in session.added if isinstance(row, ExchangeOrderRow)]
    outboxes = [row for row in session.added if isinstance(row, OutboxMessageRow)]
    first_result = _accepted_gate_result(envelope)
    outboxes[0].state = "ACKED"
    outboxes[0].external_reference = first_result.result_hash
    orders[0].state = "FILLED"
    orders[0].gate_order_id = first_result.gate_order_id
    legs[0].state = "FILLED"
    legs[0].filled_quantity = first_result.cumulative_fill
    legs[0].owned_quantity = first_result.cumulative_fill
    intent.state = "PARTIALLY_FILLED"
    reservation.state = "SUBMITTED"
    now = envelope.preview.created_at + timedelta(seconds=2)
    outboxes[1].state = "UNKNOWN_IN_FLIGHT"
    outboxes[1].claim_owner = "worker-a"
    outboxes[1].fencing_token = 1
    outboxes[1].claim_until = now + timedelta(seconds=30)
    orders[1].state = "UNKNOWN_IN_FLIGHT"
    legs[1].state = "SUBMITTING"
    claim = OutboxClaim(outboxes[1].outbox_id, "worker-a", 1, outboxes[1].claim_until)
    result = _open_gate_result(envelope, index=1)

    await SqlAlchemyOutboxRepository(cast(Any, factory)).acknowledge(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert intent.state == "PARTIALLY_FILLED"
    assert legs[0].owned_quantity == first_result.cumulative_fill
    assert legs[1].state == "WORKING"
    reconciliation = cast(
        OrderReconciliationRow,
        session._added(OrderReconciliationRow),
    )
    assert reconciliation.exchange_order_id == result.exchange_order_id
    assert reconciliation.next_poll_at == now
    assert reconciliation.completed_at is None


async def test_sql_definitive_rejection_terminates_current_and_later_siblings() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent = cast(OrderIntentRow, session._added(OrderIntentRow))
    reservation = cast(RiskReservationRow, session._added(RiskReservationRow))
    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    orders = [row for row in session.added if isinstance(row, ExchangeOrderRow)]
    outboxes = [row for row in session.added if isinstance(row, OutboxMessageRow)]
    now = envelope.preview.created_at + timedelta(seconds=1)
    intent.state = "SUBMITTING"
    legs[0].state = "SUBMITTING"
    orders[0].state = "UNKNOWN_IN_FLIGHT"
    outboxes[0].state = "UNKNOWN_IN_FLIGHT"
    outboxes[0].claim_owner = "worker-a"
    outboxes[0].fencing_token = 1
    outboxes[0].claim_until = now + timedelta(seconds=30)
    claim = OutboxClaim(outboxes[0].outbox_id, "worker-a", 1, outboxes[0].claim_until)
    result = _rejected_gate_result(envelope)

    await SqlAlchemyOutboxRepository(cast(Any, factory)).reject_definitively(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert outboxes[0].state == "ACKED"
    assert outboxes[0].external_reference == result.result_hash
    assert outboxes[1].state == "POISON"
    assert outboxes[1].poison_reason == "sibling_gate_rejected"
    assert all(order.state == "FAILED" for order in orders)
    assert all(leg.state == "FAILED" for leg in legs)
    assert intent.state == "FAILED"
    assert reservation.state == "RELEASED"
    assert reservation.released_at == now
    updates = [row for row in session.added if isinstance(row, ExchangeOrderUpdateRow)]
    assert len(updates) == 1
    assert updates[0].exchange_order_id == orders[0].exchange_order_id
    assert updates[0].state == GateVenueState.HTTP_REJECTED.value


async def test_sql_later_rejection_pauses_and_preserves_submitted_reservation() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent = cast(OrderIntentRow, session._added(OrderIntentRow))
    reservation = cast(RiskReservationRow, session._added(RiskReservationRow))
    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    orders = [row for row in session.added if isinstance(row, ExchangeOrderRow)]
    outboxes = [row for row in session.added if isinstance(row, OutboxMessageRow)]
    now = envelope.preview.created_at + timedelta(seconds=2)
    intent.state = "WORKING"
    reservation.state = "SUBMITTED"
    outboxes[0].state = "ACKED"
    outboxes[0].external_reference = _accepted_gate_result(envelope).result_hash
    orders[0].state = "WORKING"
    orders[0].gate_order_id = "810000"
    legs[0].state = "WORKING"
    outboxes[1].state = "UNKNOWN_IN_FLIGHT"
    outboxes[1].claim_owner = "worker-a"
    outboxes[1].fencing_token = 1
    outboxes[1].claim_until = now + timedelta(seconds=30)
    orders[1].state = "UNKNOWN_IN_FLIGHT"
    legs[1].state = "SUBMITTING"
    claim = OutboxClaim(outboxes[1].outbox_id, "worker-a", 1, outboxes[1].claim_until)
    result = _rejected_gate_result(envelope, index=1)

    await SqlAlchemyOutboxRepository(cast(Any, factory)).reject_definitively(
        claim,
        SendResult(result.result_hash, result),
        now=now,
    )

    assert outboxes[1].state == "ACKED"
    assert orders[1].state == "FAILED"
    assert legs[1].state == "FAILED"
    assert intent.state == "PAUSED"
    assert reservation.state == "SUBMITTED"
    assert reservation.released_at is None


async def test_uow_rejects_forged_authority_before_validation_or_database_io() -> None:
    envelope = _envelope()
    sessions = FakeSessionFactory(FakeSession())
    unit_of_work = UnitOfWork(cast(Any, sessions))

    with pytest.raises(OrderAuthorityError, match="order_authority_required"):
        await unit_of_work.save_intent_with_outbox(
            _intent(envelope),
            _plan_messages(envelope),
            cast(Any, object()),
            capability=cast(Any, object()),
        )

    assert sessions.calls == 0


async def test_uow_rejects_account_wide_overreservation_before_adding_rows() -> None:
    envelope = _envelope()
    session = FakeSession(active=(_active_reservation(envelope, spot_budget=Decimal("700")),))
    unit_of_work = UnitOfWork(cast(Any, FakeSessionFactory(session)))

    with pytest.raises(PersistenceContractError, match="risk_reservation_rejected"):
        await unit_of_work.save_intent_with_outbox(
            _intent(envelope),
            _plan_messages(envelope),
            envelope,
            capability=_mint_order_authority(),
        )

    assert session.added == []


async def test_uow_query_counts_active_and_submitted_reservations() -> None:
    envelope = _envelope()
    session = FakeSession()
    await UnitOfWork(cast(Any, FakeSessionFactory(session))).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )

    compiled = session.scalar_statements[0].compile()
    state_sets = {
        frozenset(value)
        for value in compiled.params.values()
        if isinstance(value, list | tuple | set)
    }
    assert frozenset({"ACTIVE", "SUBMITTED"}) in state_sets


def test_exact_envelope_binding_rejects_payload_or_account_conflicts() -> None:
    envelope = _envelope()
    intent = _intent(envelope)
    messages = _plan_messages(envelope)

    with pytest.raises(PersistenceContractError, match="intent_outbox_envelope_mismatch"):
        validate_intent_outbox_envelope(
            intent,
            (
                replace(
                    messages[0],
                    payload_ref="payload:018f1e2d-3c4b-7a69-c007-000000000001",
                ),
                *messages[1:],
            ),
            envelope,
        )
    with pytest.raises(PersistenceContractError, match="intent_outbox_envelope_mismatch"):
        validate_intent_outbox_envelope(
            replace(intent, hashed_account="sha256:" + "0" * 64),
            messages,
            envelope,
        )


def test_exact_envelope_binding_uses_worst_case_gap_stressed_loss() -> None:
    original = _envelope()
    preview = replace(
        original.preview,
        planned_loss=Decimal("1"),
        gap_stressed_loss=Decimal("2"),
    )
    stressed = ManualPreSendEnvelope.seal(
        payload_ref=original.payload_ref,
        intent_id=original.intent_id,
        reservation_id=original.reservation_id,
        authority=original.authority,
        hashed_account=original.hashed_account,
        preview=preview,
        risk_request=preview.to_risk_request(equity=original.initial_equity),
        initial_equity=original.initial_equity,
        initial_risk_snapshot=original.initial_risk_snapshot,
    )

    validate_intent_outbox_envelope(_intent(stressed), _plan_messages(stressed), stressed)
    with pytest.raises(PersistenceContractError, match="intent_outbox_envelope_mismatch"):
        validate_intent_outbox_envelope(
            replace(_intent(stressed), planned_loss="1"),
            _plan_messages(stressed),
            stressed,
        )


async def test_payload_store_round_trips_canonical_bytes_and_rejects_hash_corruption() -> None:
    envelope = _envelope()
    row = _payload(envelope)
    session = FakeSession(payload=row)
    store = SqlAlchemyPreSendPayloadStore(cast(Any, FakeSessionFactory(session)))

    restored = await store.get(envelope.payload_ref)

    assert restored == envelope
    row.payload_hash = "sha256:" + "0" * 64
    with pytest.raises(PersistenceContractError, match="persisted_payload_corrupt"):
        await store.get(envelope.payload_ref)


async def test_reservation_validator_requires_active_exact_exposure_and_current_risk() -> None:
    envelope = _envelope()
    row = _active_reservation(envelope, spot_budget=envelope.risk_request.spot_budget)
    row.reservation_id = envelope.reservation_id
    row.intent_id = envelope.intent_id
    row.preview_id = envelope.preview_id
    row.owner_key = envelope.base_asset
    validator = SqlAlchemyReservationValidator(
        cast(Any, FakeSessionFactory(FakeSession(payload=_payload(envelope), reservation=row)))
    )

    assert await validator.validate(
        reservation_id=envelope.reservation_id,
        preview_id=envelope.preview_id,
        request=envelope.risk_request,
        snapshot=envelope.initial_risk_snapshot,
    )
    assert not await validator.validate(
        reservation_id=envelope.reservation_id,
        preview_id=envelope.preview_id,
        request=replace(envelope.risk_request, spot_budget=Decimal("399")),
        snapshot=envelope.initial_risk_snapshot,
    )
    row.hashed_account = "sha256:" + "0" * 64
    assert not await validator.validate(
        reservation_id=envelope.reservation_id,
        preview_id=envelope.preview_id,
        request=envelope.risk_request,
        snapshot=envelope.initial_risk_snapshot,
    )
    row.hashed_account = envelope.hashed_account
    row.state = "SUBMITTED"
    assert await validator.validate(
        reservation_id=envelope.reservation_id,
        preview_id=envelope.preview_id,
        request=envelope.risk_request,
        snapshot=envelope.initial_risk_snapshot,
    )
    row.state = "RELEASED"
    assert not await validator.validate(
        reservation_id=envelope.reservation_id,
        preview_id=envelope.preview_id,
        request=envelope.risk_request,
        snapshot=envelope.initial_risk_snapshot,
    )


async def test_pre_send_poison_atomically_fails_intent_and_releases_reservation() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent_row = cast(OrderIntentRow, session._added(OrderIntentRow))
    outboxes = [row for row in session.added if isinstance(row, OutboxMessageRow)]
    orders = [row for row in session.added if isinstance(row, ExchangeOrderRow)]
    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    outbox_row = outboxes[0]
    reservation_row = cast(RiskReservationRow, session._added(RiskReservationRow))
    outbox_row.state = "UNKNOWN_IN_FLIGHT"
    outbox_row.claim_owner = "worker-a"
    outbox_row.fencing_token = 1
    outbox_row.claim_until = envelope.preview.created_at + timedelta(seconds=30)
    claim = OutboxClaim(
        outbox_id=outbox_row.outbox_id,
        claim_owner="worker-a",
        fencing_token=1,
        claim_until=outbox_row.claim_until,
    )

    await SqlAlchemyOutboxRepository(cast(Any, factory)).poison_unknown_in_flight(
        claim,
        reason="pre_send_quote_stale",
        now=envelope.preview.created_at + timedelta(seconds=1),
    )

    assert outbox_row.state == "POISON"
    assert intent_row.state == "FAILED"
    assert intent_row.version == 1
    assert reservation_row.state == "RELEASED"
    assert outboxes[1].state == "POISON"
    assert orders[0].state == orders[1].state == "FAILED"
    assert legs[0].state == legs[1].state == "FAILED"


async def test_later_pre_send_poison_preserves_prior_accepted_exposure() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent = cast(OrderIntentRow, session._added(OrderIntentRow))
    reservation = cast(RiskReservationRow, session._added(RiskReservationRow))
    outboxes = [row for row in session.added if isinstance(row, OutboxMessageRow)]
    orders = [row for row in session.added if isinstance(row, ExchangeOrderRow)]
    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    now = envelope.preview.created_at + timedelta(seconds=2)
    intent.state = "WORKING"
    reservation.state = "SUBMITTED"
    outboxes[0].state = "ACKED"
    orders[0].state = "WORKING"
    orders[0].gate_order_id = "810000"
    legs[0].state = "WORKING"
    outboxes[1].state = "UNKNOWN_IN_FLIGHT"
    outboxes[1].claim_owner = "worker-a"
    outboxes[1].fencing_token = 1
    outboxes[1].claim_until = now + timedelta(seconds=30)
    orders[1].state = "UNKNOWN_IN_FLIGHT"
    legs[1].state = "SUBMITTING"
    claim = OutboxClaim(outboxes[1].outbox_id, "worker-a", 1, outboxes[1].claim_until)

    await SqlAlchemyOutboxRepository(cast(Any, factory)).poison_unknown_in_flight(
        claim,
        reason="pre_send_quote_stale",
        now=now,
    )

    assert outboxes[1].state == "POISON"
    assert orders[1].state == "FAILED"
    assert legs[1].state == "FAILED"
    assert intent.state == "PAUSED"
    assert reservation.state == "SUBMITTED"
    assert reservation.released_at is None


async def test_authority_mismatch_atomically_fails_intent_and_releases_reservation() -> None:
    envelope = _envelope()
    session = FakeSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    intent_row = cast(OrderIntentRow, session._added(OrderIntentRow))
    outbox_row = cast(OutboxMessageRow, session._added(OutboxMessageRow))
    reservation_row = cast(RiskReservationRow, session._added(RiskReservationRow))
    outbox_row.state = "CLAIMED"
    outbox_row.claim_owner = "worker-a"
    outbox_row.fencing_token = 1
    outbox_row.claim_until = envelope.preview.created_at + timedelta(seconds=30)
    claim = OutboxClaim(
        outbox_id=outbox_row.outbox_id,
        claim_owner="worker-a",
        fencing_token=1,
        claim_until=outbox_row.claim_until,
    )
    changed = AuthorityEpochs(
        envelope.authority.execution_attestation_id,
        envelope.authority.live_epoch + 1,
        envelope.authority.risk_policy_epoch,
    )

    prepared = await SqlAlchemyOutboxRepository(cast(Any, factory)).prepare_unknown_in_flight(
        claim,
        current_authority=changed,
        now=envelope.preview.created_at + timedelta(seconds=1),
        fixed_request_expiry=envelope.preview.created_at + timedelta(seconds=30),
    )

    assert prepared is None
    assert outbox_row.state == "POISON"
    assert intent_row.state == "FAILED"
    assert intent_row.version == 1
    assert reservation_row.state == "RELEASED"


async def test_sql_send_fence_row_lock_accepts_only_exact_live_fence() -> None:
    (
        envelope,
        session,
        factory,
        _intent_row,
        outbox_row,
        _reservation_row,
        claim,
    ) = await _unknown_send_fence_rows()

    verified = await SqlAlchemyOutboxRepository(cast(Any, factory)).verify_send_fence(
        claim,
        expected_authority=envelope.authority,
        now=envelope.preview.created_at + timedelta(seconds=1),
    )

    assert verified is True
    assert outbox_row.state == "UNKNOWN_IN_FLIGHT"
    assert session.get_calls[-1] == (OutboxMessageRow, outbox_row.outbox_id, True)


async def test_sql_send_fence_ignores_stale_entry_authority_for_protection() -> None:
    (
        envelope,
        _,
        factory,
        _,
        outbox,
        _,
        claim,
    ) = await _unknown_send_fence_rows()
    outbox.exposure_increasing = False
    changed = AuthorityEpochs(
        envelope.authority.execution_attestation_id,
        envelope.authority.live_epoch + 1,
        envelope.authority.risk_policy_epoch,
    )

    verified = await SqlAlchemyOutboxRepository(
        cast(Any, factory)
    ).verify_send_fence(
        claim,
        expected_authority=changed,
        now=envelope.preview.created_at + timedelta(seconds=1),
    )

    assert verified is True
    assert outbox.state == OutboxState.UNKNOWN_IN_FLIGHT.value


async def test_sql_send_fence_holds_account_transaction_through_submission() -> None:
    (
        envelope,
        session,
        factory,
        _,
        outbox,
        _,
        claim,
    ) = await _unknown_send_fence_rows()
    session.transaction = FakeTransaction()
    repository = SqlAlchemyOutboxRepository(cast(Any, factory))

    async with repository.hold_send_fence(
        claim,
        expected_authority=envelope.authority,
        now=envelope.preview.created_at + timedelta(seconds=1),
        capability=_mint_order_authority(),
    ) as fence:
        assert fence is not None
        assert session.transaction.entered is True
        assert session.transaction.exited is False
        assert any("pg_advisory_xact_lock" in str(item) for item in session.executed)
        assert session.get_calls[-1] == (
            OutboxMessageRow,
            outbox.outbox_id,
            True,
        )
        await fence.mark_submission_unknown(
            reason="gate_submission_unknown",
            occurred_at=envelope.preview.created_at + timedelta(seconds=2),
        )
        control = cast(ExecutionControlRow, session._added(ExecutionControlRow))
        assert control.state == "PAUSE_NEW_EXPOSURE"
        assert control.incident_epoch == 1
        assert isinstance(session._added(ExecutionIncidentRow), ExecutionIncidentRow)

    assert session.transaction.exited is True


async def test_sql_send_fence_authority_mismatch_atomically_poison_fails_and_releases() -> None:
    (
        envelope,
        _session,
        factory,
        intent_row,
        outbox_row,
        reservation_row,
        claim,
    ) = await _unknown_send_fence_rows()
    changed = AuthorityEpochs(
        envelope.authority.execution_attestation_id,
        envelope.authority.live_epoch,
        envelope.authority.risk_policy_epoch + 1,
    )

    verified = await SqlAlchemyOutboxRepository(cast(Any, factory)).verify_send_fence(
        claim,
        expected_authority=changed,
        now=envelope.preview.created_at + timedelta(seconds=1),
    )

    assert verified is False
    assert outbox_row.state == "POISON"
    assert outbox_row.poison_reason == "authority_epoch_mismatch"
    assert intent_row.state == "FAILED"
    assert reservation_row.state == "RELEASED"


async def test_outbox_mutation_acquires_account_lock_before_outbox_row_lock() -> None:
    class LockOrderingSession(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.lock_events: list[str] = []

        async def execute(self, statement: object) -> None:
            if "pg_advisory_xact_lock" in str(statement):
                self.lock_events.append("account")
            await super().execute(statement)

        async def get(
            self,
            model: type[object],
            key: str,
            *,
            with_for_update: bool = False,
        ) -> object | None:
            if model is OutboxMessageRow and with_for_update:
                self.lock_events.append("outbox")
            return await super().get(
                model,
                key,
                with_for_update=with_for_update,
            )

    envelope = _envelope()
    session = LockOrderingSession()
    factory = FakeSessionFactory(session)
    await UnitOfWork(cast(Any, factory)).save_intent_with_outbox(
        _intent(envelope),
        _plan_messages(envelope),
        envelope,
        capability=_mint_order_authority(),
    )
    outbox = cast(OutboxMessageRow, session._added(OutboxMessageRow))
    outbox.state = OutboxState.UNKNOWN_IN_FLIGHT.value
    outbox.claim_owner = "lock-order-worker"
    outbox.fencing_token = 1
    outbox.claim_until = envelope.preview.created_at + timedelta(seconds=30)
    claim = OutboxClaim(
        outbox.outbox_id,
        outbox.claim_owner,
        outbox.fencing_token,
        outbox.claim_until,
    )
    session.lock_events.clear()

    await SqlAlchemyOutboxRepository(
        cast(Any, factory)
    ).poison_unknown_in_flight(
        claim,
        reason="pre_send_quote_stale",
        now=envelope.preview.created_at + timedelta(seconds=1),
    )

    assert session.lock_events[:2] == ["account", "outbox"]


async def test_account_exposure_poison_query_filters_account_before_row_lock() -> None:
    envelope = _envelope()
    intent = _intent_row(_intent(envelope))
    session = FakeSession(intent=intent)
    session.add(intent)

    await _poison_pending_account_exposure(
        cast(Any, session),
        intent=intent,
        reason="critical_execution_latch",
        now=envelope.preview.created_at,
    )

    statement = next(
        item
        for item in session.scalar_statements
        if "FROM outbox_message" in str(item)
    )
    rendered = str(statement)
    assert "order_intent.environment" in rendered
    assert "order_intent.hashed_account" in rendered
    assert "outbox_message.intent_id IN" in rendered
    assert "FOR UPDATE" in rendered


@pytest.mark.parametrize(
    "mismatch",
    ["state", "owner", "fence", "lease", "request_expiry"],
)
async def test_sql_send_fence_rejects_stale_or_expired_claim(mismatch: str) -> None:
    (
        envelope,
        _session,
        factory,
        _intent_row,
        outbox_row,
        _reservation_row,
        claim,
    ) = await _unknown_send_fence_rows()
    checked_at = envelope.preview.created_at + timedelta(seconds=2)
    if mismatch == "state":
        outbox_row.state = "ACKED"
    elif mismatch == "owner":
        outbox_row.claim_owner = "worker-b"
    elif mismatch == "fence":
        outbox_row.fencing_token += 1
    elif mismatch == "lease":
        outbox_row.claim_until = checked_at
    else:
        outbox_row.fixed_request_expiry = checked_at

    verified = await SqlAlchemyOutboxRepository(cast(Any, factory)).verify_send_fence(
        claim,
        expected_authority=envelope.authority,
        now=checked_at,
    )

    assert verified is False
