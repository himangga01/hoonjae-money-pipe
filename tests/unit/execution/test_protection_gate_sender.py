"""Persisted protection-order dispatch contracts."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import NAMESPACE_URL, uuid5

import pytest
from tests.unit.execution.test_gate_sender import (
    PayloadStore,
    RecordingGateClient,
    _message,
)
from tests.unit.execution.test_pre_send import _envelope
from tests.unit.execution.test_pre_send import METADATA_HASH, _preview
from tests.unit.persistence.test_durable_manual_uow import (
    FakeSession,
    FakeSessionFactory,
    _intent,
    _payload,
)
from tests.unit.execution.test_outbox import (
    AUTHORITY as DISPATCH_AUTHORITY,
    ORDER_CAPABILITY as DISPATCH_CAPABILITY,
    T0 as DISPATCH_T0,
    RecordingSender,
    StaticAuthority,
    StaticPreSendGuard,
    pending_message as dispatcher_pending_message,
)
from tests.contract.gate.test_spot_recovery import (
    EXPIRY_MS,
    ORDER_CAPABILITY,
    client as spot_client,
    spot_order,
)
from tests.contract.gate.test_trigger_recovery import (
    EXPIRY_MS as TRIGGER_EXPIRY_MS,
    ORDER_CAPABILITY as TRIGGER_CAPABILITY,
    client as trigger_client,
    parent_payload,
    trigger_request,
)

from money_pipe.config import Environment
from money_pipe.domain.enums import (
    MarketType,
    OrderLegType,
    OrderSide,
    PositionDirection,
    SubmissionAction,
    VenueQuantityUnit,
)
from money_pipe.exchange.gate.client import GateRestClient
from money_pipe.exchange.gate.models import (
    SpotFill,
    SpotOrder,
    SpotOrderReconciliationState,
    SpotOrderSubmission,
)
from money_pipe.exchange.gate.models import GateHttpResponse
from money_pipe.exchange.gate.models import (
    FuturesOrderReconciliationState,
    FuturesOrderSubmission,
    FuturesFill,
    ReduceOnlyOrder,
    SpotTriggerReconciliationState,
    SpotTriggerRequest,
    SpotTriggerSubmission,
    TriggerReconciliationState,
    TriggerRequest,
    TriggerSubmission,
)
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.execution.dispatcher import Dispatcher, DispatchOutcome
from money_pipe.execution.outbox import InMemoryOutboxRepository
from money_pipe.execution.gate_result import (
    GateAuthoritativeOrderSnapshot,
    GateOrderDisposition,
    GateSubmissionOutcome,
    NormalizedGateFill,
    VenueOrderState,
)
from money_pipe.execution.reconciliation import ReconciliationContext
from money_pipe.execution import gate_sender
from money_pipe.execution.identity import LogicalSubmission, LogicalSubmissionRegistry
from money_pipe.persistence.models import ExchangeOrderRow
from money_pipe.persistence.repository import (
    SqlAlchemyPreSendPayloadStore,
    _intent_row,
    _persist_protection_order_plan,
)
from money_pipe.execution.protection import ProtectionPlan
from money_pipe.persistence.models import ExitAttemptRow, OrderLegRow

pytestmark = pytest.mark.unit


def _identity(
    *,
    leg_type: OrderLegType,
    side: OrderSide,
    price: str,
    quantity: str,
):
    envelope = _envelope()
    return LogicalSubmissionRegistry().register(
        LogicalSubmission(
            environment=Environment.TESTNET,
            hashed_subaccount=envelope.hashed_account,
            intent_id=envelope.intent_id,
            leg_type=leg_type,
            leg_index=0,
            protection_generation=1,
            exit_attempt_sequence=1 if leg_type is OrderLegType.STOP else None,
            action=SubmissionAction.CLOSE,
            side=side,
            quantized_price=Decimal(price),
            quantized_quantity=Decimal(quantity),
        )
    )


def test_persisted_protection_mutation_binds_exact_logical_order() -> None:
    mutation_type = getattr(gate_sender, "PersistedGateMutation", None)

    assert mutation_type is not None
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = mutation_type(
        payload_ref=_envelope().payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:protection-stop")
        ),
        intent_id=_envelope().intent_id,
        market=MarketType.PERPETUAL,
        symbol="BTC_USDT",
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        gate_order_id=None,
    )

    assert mutation.identity is identity
    assert mutation.identity.submission.leg_type is OrderLegType.STOP


async def test_persisted_spot_target_uses_exact_close_identity_not_entry_sequence() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="110",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:protection-target")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id=None,
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    store = Store(envelope)
    client = RecordingGateClient()
    sender = gate_sender.ManualGateSender(
        payload_store=store,
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=envelope.fingerprint,
        capability=_mint_order_authority(),
    )

    assert receipt.gate_order_result is not None
    assert receipt.gate_order_result.exchange_order_id == mutation.exchange_order_id
    assert len(client.created) == 1
    sent = client.created[0][0]
    assert isinstance(sent, SpotOrder)
    assert sent.side == OrderSide.SELL.value
    assert sent.amount == Decimal("2")
    assert sent.price == Decimal("110")
    assert client.created[0][1] is identity


async def test_spot_close_target_is_a_sell_limit_bound_to_close_identity() -> None:
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="65000.1",
        quantity="0.1234",
    )
    order = spot_order(side=OrderSide.SELL.value)
    gate, transport, _ = spot_client(
        [GateHttpResponse(status_code=201, payload={"id": "99887766"})]
    )

    await gate.create_spot_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert len(transport.requests) == 1
    assert transport.requests[0].path == "/spot/orders"
    assert b'"side":"sell"' in transport.requests[0].body


def test_spot_stop_builds_an_exact_price_trigger_not_an_ordinary_limit() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:unsupported-spot-stop")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id=None,
    )

    leg = gate_sender._persisted_gate_leg(mutation)

    assert leg.spot_order is None
    assert leg.futures_order is None
    assert leg.trigger_request is None
    spot_trigger = getattr(leg, "spot_trigger_request", None)
    assert spot_trigger is not None
    assert spot_trigger.payload == {
        "trigger": {
            "price": "90",
            "rule": "<=",
            "expiration": 86_400,
        },
        "put": {
            "type": "market",
            "side": "sell",
            "price": "0",
            "amount": "2",
            "account": "normal",
            "time_in_force": "ioc",
            "text": "api",
            "auto_borrow": False,
            "auto_repay": False,
        },
        "market": envelope.symbol,
    }


async def test_persisted_spot_stop_sends_price_order_and_returns_parent_id() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:spot-stop-price-order")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id=None,
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    class Client(RecordingGateClient):
        async def create_spot_order(self, *args: object, **kwargs: object):
            raise AssertionError("ordinary_spot_order_must_not_send_stop")

        async def create_spot_trigger(
            self,
            request: SpotTriggerRequest,
            **kwargs: object,
        ) -> SpotTriggerSubmission:
            self.created.append(
                (
                    request,
                    kwargs["identity"],
                    kwargs["capability"],
                    kwargs["request_expiry_ms"],
                )
            )
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.SUBMITTED,
                parent_id="9001",
                child_order_id=None,
            )

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=envelope.fingerprint,
        capability=_mint_order_authority(),
    )

    assert receipt.gate_order_result is not None
    assert receipt.gate_order_result.gate_order_id == "9001"
    assert receipt.gate_order_result.requested_venue_quantity == Decimal("2")
    assert len(client.created) == 1
    assert isinstance(client.created[0][0], SpotTriggerRequest)
    assert client.created[0][1] is identity


async def test_spot_stop_reader_preserves_terminal_ioc_partial_fill_and_left() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:spot-stop-ioc-partial")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    child = SpotOrderSubmission(
        state=SpotOrderReconciliationState.FAILED,
        order_id="7001",
        fill_ids=("6001",),
        status="closed",
        finish_as="ioc",
        fills=(
            SpotFill(
                fill_id="6001",
                order_id="7001",
                symbol=envelope.symbol,
                side=OrderSide.SELL,
                amount=Decimal("1"),
                price=Decimal("89"),
                fee=Decimal("0.01"),
                fee_currency="USDT",
                create_time=Decimal(str(envelope.preview.created_at.timestamp())),
                deal=Decimal("89"),
                role="taker",
            ),
        ),
        order_amount=Decimal("2"),
        order_left=Decimal("1"),
        filled_base=Decimal("1"),
        filled_quote=Decimal("89"),
    )

    class Client(RecordingGateClient):
        async def resolve_spot_trigger(
            self,
            parent_id: str,
            request: SpotTriggerRequest,
            *,
            identity: object,
        ) -> SpotTriggerSubmission:
            assert parent_id == "9001"
            assert request.amount == Decimal("2")
            assert identity is mutation.identity
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.FAILED,
                parent_id=parent_id,
                child_order_id="7001",
                parent_status="finish",
                child=child,
            )

    reader = gate_sender.ManualGateOrderReader(
        payload_store=Store(envelope),
        client=cast(GateRestClient, Client()),
    )
    observed = await reader.read_order(
        ReconciliationContext(
            exchange_order_id=mutation.exchange_order_id,
            gate_order_id="9001",
            client_text=identity.client_text,
            prior_submission_outcome=GateSubmissionOutcome.RECONCILED_OPEN,
            requested_venue_quantity=Decimal("2"),
            venue_quantity_unit=VenueQuantityUnit.BASE_ASSET,
            quanto_multiplier=Decimal(1),
            payload_ref=envelope.payload_ref,
            submission_sequence=2,
            request_started_at=envelope.preview.created_at,
            fixed_request_expiry=envelope.preview.created_at
            + timedelta(seconds=30),
        )
    )

    assert observed.outcome is GateSubmissionOutcome.RECONCILED_TERMINAL
    assert observed.snapshot is not None
    assert observed.snapshot.gate_order_id == "9001"
    assert observed.snapshot.venue_state is VenueOrderState.CANCELLED
    assert observed.snapshot.cumulative_venue_fill == Decimal("1")
    assert observed.snapshot.left_venue_quantity == Decimal("1")
    assert observed.snapshot.finish_as == "ioc"


async def test_spot_stop_unknown_reconcile_uses_reads_without_create() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:spot-stop-unknown-read")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id=None,
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    class Client(RecordingGateClient):
        async def reconcile_spot_trigger(
            self,
            request: SpotTriggerRequest,
            **kwargs: object,
        ) -> SpotTriggerSubmission:
            self.reconciled.append(
                (
                    request,
                    kwargs["identity"],
                    kwargs["sent_at"],
                    kwargs["request_expiry_ms"],
                )
            )
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.PARENT_OPEN,
                parent_id="9001",
                child_order_id=None,
                parent_status="open",
            )

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    recovered = await sender.reconcile(message)

    assert len(recovered) == 1
    assert recovered[0].gate_order_result is not None
    assert recovered[0].gate_order_result.gate_order_id == "9001"
    assert len(client.reconciled) == 1
    assert client.created == []


async def test_futures_target_uses_reduce_only_non_reversing_close() -> None:
    terms = FuturesExecutionTerms(
        symbol="SYN_USDT",
        metadata_hash=METADATA_HASH,
        quanto_multiplier=Decimal("0.001"),
        contract_quantum=Decimal("1"),
        contract_min=Decimal("1"),
        contract_max=Decimal("1000000"),
        price_tick=Decimal("0.01"),
    )
    envelope = _envelope(
        preview=_preview(
            market=MarketType.PERPETUAL,
            leverage=Decimal("2"),
            budget=Decimal("100"),
            futures_execution_terms=terms,
        )
    )
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="110",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:futures-protection-target")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.PERPETUAL,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=terms.quanto_multiplier,
        gate_order_id=None,
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    class Client(RecordingGateClient):
        async def create_futures_order(self, *args: object, **kwargs: object):
            raise AssertionError("ordinary_futures_create_must_not_send_exit")

        async def create_reduce_only_order(
            self,
            order: object,
            **kwargs: object,
        ) -> FuturesOrderSubmission:
            self.created.append(
                (
                    order,
                    kwargs["identity"],
                    kwargs["capability"],
                    kwargs["request_expiry_ms"],
                )
            )
            return FuturesOrderSubmission(
                FuturesOrderReconciliationState.SUBMITTED,
                "7001",
            )

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=envelope.fingerprint,
        capability=_mint_order_authority(),
    )

    assert receipt.gate_order_result is not None
    assert len(client.created) == 1
    close = client.created[0][0]
    assert isinstance(close, ReduceOnlyOrder)
    assert close.reduce_only is True
    assert close.close is False
    assert close.size == Decimal("-2")
    assert close.economic_quantity == Decimal("2")


async def test_futures_stop_uses_mark_price_reduce_only_trigger() -> None:
    terms = FuturesExecutionTerms(
        symbol="SYN_USDT",
        metadata_hash=METADATA_HASH,
        quanto_multiplier=Decimal("0.001"),
        contract_quantum=Decimal("1"),
        contract_min=Decimal("1"),
        contract_max=Decimal("1000000"),
        price_tick=Decimal("0.01"),
    )
    envelope = _envelope(
        preview=_preview(
            market=MarketType.PERPETUAL,
            leverage=Decimal("2"),
            budget=Decimal("100"),
            futures_execution_terms=terms,
        )
    )
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:futures-protection-stop")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.PERPETUAL,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=terms.quanto_multiplier,
        gate_order_id=None,
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    class Client(RecordingGateClient):
        async def create_trigger(
            self,
            request: TriggerRequest,
            **kwargs: object,
        ) -> TriggerSubmission:
            self.created.append(
                (
                    request,
                    None,
                    kwargs["capability"],
                    kwargs["request_expiry_ms"],
                )
            )
            return TriggerSubmission(
                TriggerReconciliationState.SUBMITTED,
                "9001",
                None,
            )

        async def reconcile_trigger(
            self,
            request: TriggerRequest,
            **kwargs: object,
        ) -> TriggerSubmission:
            self.reconciled.append(
                (
                    request,
                    None,
                    kwargs["sent_at"],
                    kwargs["request_expiry_ms"],
                )
            )
            return TriggerSubmission(
                TriggerReconciliationState.PARENT_OPEN,
                "9001",
                None,
            )

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=envelope.fingerprint,
        capability=_mint_order_authority(),
    )
    recovered = await sender.reconcile(message)

    assert receipt.gate_order_result is not None
    assert receipt.gate_order_result.gate_order_id == "9001"
    trigger = client.created[0][0]
    assert isinstance(trigger, TriggerRequest)
    assert trigger.position == PositionDirection.LONG.value
    assert trigger.signed_size == "-2"
    assert trigger.trigger_price == "90"
    assert trigger.payload["initial"] == {
        "contract": envelope.symbol,
        "price": "0",
        "reduce_only": True,
        "size": -2,
    }
    assert trigger.payload["trigger"]["price_type"] == 1
    assert len(recovered) == 1
    assert recovered[0].gate_order_result is not None
    assert (
        recovered[0].gate_order_result.venue_state
        is VenueOrderState.WORKING
    )
    assert len(client.reconciled) == 1


async def test_sqlalchemy_payload_store_restores_exact_protection_identity() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="110",
        quantity="2",
    )
    exchange_order_id = str(
        uuid5(NAMESPACE_URL, "money-pipe:test:persisted-target-loader")
    )
    order = ExchangeOrderRow(
        exchange_order_id=exchange_order_id,
        intent_id=envelope.intent_id,
        leg_id=None,
        exit_attempt_id=None,
        client_text=identity.client_text,
        logical_submission_hash=identity.full_hash,
        logical_submission_bytes=identity.canonical_bytes,
        gate_order_id="8001",
        side=identity.submission.side.value,
        action=identity.submission.action.value,
        price=identity.submission.quantized_price,
        requested_venue_quantity=identity.submission.quantized_quantity,
        venue_quantity_unit=VenueQuantityUnit.BASE_ASSET.value,
        quanto_multiplier=Decimal(1),
        venue_state="WORKING",
        cumulative_venue_fill=Decimal(0),
        finish_as=None,
        terminal_at=None,
        last_reconciled_at=None,
        version=1,
        created_at=envelope.preview.created_at,
    )
    session = FakeSession(
        payload=_payload(envelope),
        intent=_intent_row(_intent(envelope)),
    )
    session.add(order)
    store = SqlAlchemyPreSendPayloadStore(
        cast(Any, FakeSessionFactory(session))
    )

    mutation = await store.get_mutation(exchange_order_id)

    assert mutation is not None
    assert mutation.exchange_order_id == exchange_order_id
    assert mutation.identity == identity
    assert mutation.gate_order_id == "8001"


async def test_gate_cancel_merges_fired_futures_stop_partial_fill() -> None:
    terms = FuturesExecutionTerms(
        symbol="SYN_USDT",
        metadata_hash=METADATA_HASH,
        quanto_multiplier=Decimal("0.001"),
        contract_quantum=Decimal("1"),
        contract_min=Decimal("1"),
        contract_max=Decimal("1000000"),
        price_tick=Decimal("0.01"),
    )
    envelope = _envelope(
        preview=_preview(
            market=MarketType.PERPETUAL,
            leverage=Decimal("2"),
            budget=Decimal("100"),
            futures_execution_terms=terms,
        )
    )
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:cancel-protection-stop")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.PERPETUAL,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=terms.quanto_multiplier,
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    class Client(RecordingGateClient):
        def __init__(self) -> None:
            super().__init__()
            self.cancelled: list[tuple[str, object, int]] = []
            self.result = TriggerSubmission(
                TriggerReconciliationState.CHILD_OPEN,
                "9001",
                "7001",
                fill_ids=("6001",),
                parent_finish_as="succeeded",
                fills=(
                    FuturesFill(
                        fill_id="6001",
                        order_id="7001",
                        contract=envelope.symbol,
                        size=Decimal("-1"),
                        price=Decimal("89"),
                        fee=Decimal("0.01"),
                        create_time=Decimal(
                            str(envelope.preview.created_at.timestamp())
                        ),
                        close_size=Decimal("1"),
                    ),
                ),
                order_size=Decimal("-2"),
                order_left=Decimal("-1"),
                position_size=Decimal("1"),
            )

        async def cancel_futures_trigger(
            self,
            parent_id: str,
            **kwargs: object,
        ) -> TriggerSubmission:
            self.cancelled.append(
                (
                    parent_id,
                    kwargs["capability"],
                    cast(int, kwargs["request_expiry_ms"]),
                )
            )
            return self.result

        async def resolve_trigger(self, parent_id: str) -> TriggerSubmission:
            assert parent_id == "9001"
            return self.result

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        kind=gate_sender.OutboxKind.GATE_CANCEL,
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=0,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=None,
        capability=_mint_order_authority(),
    )
    recovered = await sender.reconcile(message)

    assert receipt.gate_order_result is not None
    assert (
        receipt.gate_order_result.venue_state
        is VenueOrderState.PARTIALLY_FILLED
    )
    assert receipt.gate_order_result.cumulative_fill == Decimal("1")
    assert receipt.external_reference.startswith("sha256:")
    assert [call[0] for call in client.cancelled] == ["9001"]
    assert client.created == []
    assert recovered == (receipt,)
    client.result = TriggerSubmission(
        TriggerReconciliationState.FAILED,
        "9001",
        None,
        parent_finish_as="failed",
    )
    terminal = await sender.reconcile(message)
    assert len(terminal) == 1
    assert terminal[0].gate_order_result is not None
    assert (
        terminal[0].gate_order_result.venue_state
        is VenueOrderState.FAILED
    )
    assert (
        terminal[0].gate_order_result.disposition
        is GateOrderDisposition.REJECTED
    )
    assert terminal[0].gate_order_result.cumulative_fill == Decimal(0)


async def test_gate_cancel_merges_fired_spot_stop_fill() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:cancel-spot-stop")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    class Client(RecordingGateClient):
        def __init__(self) -> None:
            super().__init__()
            self.cancelled: list[tuple[str, SpotTriggerRequest]] = []

        async def cancel_spot_trigger(
            self,
            parent_id: str,
            request: SpotTriggerRequest,
            **kwargs: object,
        ) -> SpotTriggerSubmission:
            assert kwargs["identity"] is mutation.identity
            self.cancelled.append((parent_id, request))
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.RECONCILED,
                parent_id=parent_id,
                child_order_id="7001",
                parent_status="finish",
                child=SpotOrderSubmission(
                    state=SpotOrderReconciliationState.RECONCILED,
                    order_id="7001",
                    fill_ids=("6001",),
                    status="closed",
                    finish_as="filled",
                    fills=(
                        SpotFill(
                            fill_id="6001",
                            order_id="7001",
                            symbol=envelope.symbol,
                            side=OrderSide.SELL,
                            amount=Decimal("2"),
                            price=Decimal("89"),
                            fee=Decimal("0.01"),
                            fee_currency="USDT",
                            create_time=Decimal(
                                str(envelope.preview.created_at.timestamp())
                            ),
                            deal=Decimal("178"),
                        ),
                    ),
                    order_amount=Decimal("2"),
                    order_left=Decimal(0),
                    filled_base=Decimal("2"),
                    filled_quote=Decimal("178"),
                ),
            )

        async def resolve_spot_trigger(
            self,
            parent_id: str,
            request: SpotTriggerRequest,
            *,
            identity: object,
        ) -> SpotTriggerSubmission:
            assert request.amount == Decimal("2")
            assert identity is mutation.identity
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.RECONCILED,
                parent_id=parent_id,
                child_order_id="7001",
                parent_status="finish",
                child=SpotOrderSubmission(
                    state=SpotOrderReconciliationState.RECONCILED,
                    order_id="7001",
                    fill_ids=("6001",),
                    status="closed",
                    finish_as="filled",
                    fills=(
                        SpotFill(
                            fill_id="6001",
                            order_id="7001",
                            symbol=envelope.symbol,
                            side=OrderSide.SELL,
                            amount=Decimal("2"),
                            price=Decimal("89"),
                            fee=Decimal("0.01"),
                            fee_currency="USDT",
                            create_time=Decimal(
                                str(envelope.preview.created_at.timestamp())
                            ),
                            deal=Decimal("178"),
                        ),
                    ),
                    order_amount=Decimal("2"),
                    order_left=Decimal(0),
                    filled_base=Decimal("2"),
                    filled_quote=Decimal("178"),
                ),
            )

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        kind=gate_sender.OutboxKind.GATE_CANCEL,
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=None,
        capability=_mint_order_authority(),
    )
    recovered = await sender.reconcile(message)

    assert [item[0] for item in client.cancelled] == ["9001"]
    assert receipt.gate_order_result is not None
    assert receipt.gate_order_result.venue_state is VenueOrderState.FILLED
    assert receipt.gate_order_result.cumulative_fill == Decimal("2")
    assert recovered == (receipt,)
    assert client.created == []


async def test_gate_cancel_spot_target_returns_authoritative_terminal_result() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="110",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:cancel-spot-target")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    snapshot = GateAuthoritativeOrderSnapshot.build(
        gate_order_id="9001",
        client_text=identity.client_text,
        venue_state=VenueOrderState.CANCELLED,
        requested_venue_quantity=Decimal("2"),
        cumulative_venue_fill=Decimal(0),
        left_venue_quantity=Decimal("2"),
        fills=(),
        finish_as="cancelled",
        observed_at=envelope.preview.created_at,
    )

    class Client(RecordingGateClient):
        async def cancel_spot_order(
            self,
            order: SpotOrder,
            **kwargs: object,
        ) -> SpotOrderSubmission:
            assert kwargs["identity"] is mutation.identity
            assert kwargs["gate_order_id"] == "9001"
            self.created.append(
                (
                    order,
                    kwargs["identity"],
                    kwargs["capability"],
                    kwargs["request_expiry_ms"],
                )
            )
            return SpotOrderSubmission(
                outcome=GateSubmissionOutcome.RECONCILED_TERMINAL,
                snapshot=snapshot,
                state=SpotOrderReconciliationState.FAILED,
                order_id="9001",
                status="cancelled",
                finish_as="cancelled",
                order_amount=Decimal("2"),
                order_left=Decimal("2"),
                filled_base=Decimal(0),
                filled_quote=Decimal(0),
            )

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        kind=gate_sender.OutboxKind.GATE_CANCEL,
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=None,
        capability=_mint_order_authority(),
    )

    assert receipt.gate_order_result is not None
    assert receipt.external_reference == receipt.gate_order_result.result_hash
    assert receipt.gate_order_result.gate_order_id == "9001"
    assert receipt.gate_order_result.venue_state is VenueOrderState.CANCELLED
    assert receipt.gate_order_result.order_left == Decimal("2")
    assert receipt.gate_order_result.finish_as == "cancelled"
    assert len(client.created) == 1


@pytest.mark.parametrize("mode", ("working", "ambiguous"))
async def test_gate_cancel_spot_target_does_not_ack_nonterminal_outcome(
    mode: str,
) -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="110",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(
                NAMESPACE_URL,
                f"money-pipe:test:cancel-spot-target-{mode}",
            )
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    working_snapshot = GateAuthoritativeOrderSnapshot.build(
        gate_order_id="9001",
        client_text=identity.client_text,
        venue_state=VenueOrderState.WORKING,
        requested_venue_quantity=Decimal("2"),
        cumulative_venue_fill=Decimal(0),
        left_venue_quantity=Decimal("2"),
        fills=(),
        finish_as=None,
        observed_at=envelope.preview.created_at,
    )

    class Client(RecordingGateClient):
        def __init__(self) -> None:
            super().__init__()
            self.cancel_calls = 0

        async def cancel_spot_order(
            self,
            order: SpotOrder,
            **kwargs: object,
        ) -> SpotOrderSubmission:
            assert kwargs["identity"] is mutation.identity
            assert kwargs["gate_order_id"] == "9001"
            self.cancel_calls += 1
            if mode == "ambiguous":
                return SpotOrderSubmission(
                    outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
                    state=SpotOrderReconciliationState.AMBIGUOUS,
                    order_id="9001",
                )
            return SpotOrderSubmission(
                outcome=GateSubmissionOutcome.RECONCILED_OPEN,
                snapshot=working_snapshot,
                state=SpotOrderReconciliationState.ORDER_OPEN,
                order_id="9001",
                status="open",
                order_amount=Decimal("2"),
                order_left=Decimal("2"),
                filled_base=Decimal(0),
                filled_quote=Decimal(0),
            )

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        kind=gate_sender.OutboxKind.GATE_CANCEL,
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    with pytest.raises(
        TimeoutError,
        match="^manual_gate_cancel_outcome_unknown$",
    ):
        await sender.send(
            message,
            payload_fingerprint=None,
            capability=_mint_order_authority(),
        )

    assert client.cancel_calls == 1


async def test_gate_cancel_spot_target_preserves_already_terminal_fill() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="110",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:cancel-spot-target-filled")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    event_time = Decimal(str(envelope.preview.created_at.timestamp()))
    raw_fill = SpotFill(
        fill_id="6001",
        order_id="9001",
        symbol=envelope.symbol,
        side=OrderSide.SELL,
        amount=Decimal("2"),
        price=Decimal("109"),
        fee=Decimal("0.01"),
        fee_currency="USDT",
        create_time=event_time,
        deal=Decimal("218"),
    )
    normalized_fill = NormalizedGateFill(
        gate_trade_id="6001",
        quantity=Decimal("2"),
        price=Decimal("109"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=event_time,
    )
    snapshot = GateAuthoritativeOrderSnapshot.build(
        gate_order_id="9001",
        client_text=identity.client_text,
        venue_state=VenueOrderState.FILLED,
        requested_venue_quantity=Decimal("2"),
        cumulative_venue_fill=Decimal("2"),
        left_venue_quantity=Decimal(0),
        fills=(normalized_fill,),
        finish_as="filled",
        observed_at=envelope.preview.created_at,
    )

    class Client(RecordingGateClient):
        async def cancel_spot_order(
            self,
            order: SpotOrder,
            **kwargs: object,
        ) -> SpotOrderSubmission:
            assert kwargs["identity"] is mutation.identity
            assert kwargs["gate_order_id"] == "9001"
            return SpotOrderSubmission(
                outcome=GateSubmissionOutcome.RECONCILED_TERMINAL,
                snapshot=snapshot,
                state=SpotOrderReconciliationState.RECONCILED,
                order_id="9001",
                fill_ids=("6001",),
                status="closed",
                finish_as="filled",
                fills=(raw_fill,),
                order_amount=Decimal("2"),
                order_left=Decimal(0),
                filled_base=Decimal("2"),
                filled_quote=Decimal("218"),
            )

    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, Client()),
    )
    message = replace(
        _message(envelope),
        kind=gate_sender.OutboxKind.GATE_CANCEL,
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=None,
        capability=_mint_order_authority(),
    )

    assert receipt.gate_order_result is not None
    assert receipt.gate_order_result.venue_state is VenueOrderState.FILLED
    assert receipt.gate_order_result.finish_as == "filled"


async def test_unknown_spot_target_cancel_reconciles_same_id_without_delete() -> None:
    envelope = _envelope()
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="110",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:reconcile-spot-target-cancel")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.SPOT,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal(1),
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    snapshot = GateAuthoritativeOrderSnapshot.build(
        gate_order_id="9001",
        client_text=identity.client_text,
        venue_state=VenueOrderState.CANCELLED,
        requested_venue_quantity=Decimal("2"),
        cumulative_venue_fill=Decimal(0),
        left_venue_quantity=Decimal("2"),
        fills=(),
        finish_as="cancelled",
        observed_at=envelope.preview.created_at,
    )

    class Client(RecordingGateClient):
        async def cancel_spot_order(self, *args: object, **kwargs: object):
            raise AssertionError("unknown_cancel_must_not_delete_again")

        async def reconcile_spot_order(
            self,
            order: SpotOrder,
            **kwargs: object,
        ) -> SpotOrderSubmission:
            assert kwargs["identity"] is mutation.identity
            assert kwargs["gate_order_id"] == "9001"
            self.reconciled.append(
                (
                    order,
                    kwargs["identity"],
                    kwargs["sent_at"],
                    kwargs["request_expiry_ms"],
                )
            )
            return SpotOrderSubmission(
                outcome=GateSubmissionOutcome.RECONCILED_TERMINAL,
                snapshot=snapshot,
                state=SpotOrderReconciliationState.FAILED,
                order_id="9001",
                status="cancelled",
                finish_as="cancelled",
                order_amount=Decimal("2"),
                order_left=Decimal("2"),
                filled_base=Decimal(0),
                filled_quote=Decimal(0),
            )

    client = Client()
    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    message = replace(
        _message(envelope),
        kind=gate_sender.OutboxKind.GATE_CANCEL,
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    recovered = await sender.reconcile(message)

    assert len(recovered) == 1
    assert recovered[0].gate_order_result is not None
    assert recovered[0].gate_order_result.gate_order_id == "9001"
    assert recovered[0].gate_order_result.venue_state is VenueOrderState.CANCELLED
    assert len(client.reconciled) == 1
    assert client.created == []


async def test_gate_cancel_futures_target_preserves_already_terminal_fill() -> None:
    terms = FuturesExecutionTerms(
        symbol="SYN_USDT",
        metadata_hash=METADATA_HASH,
        quanto_multiplier=Decimal("0.001"),
        contract_quantum=Decimal("1"),
        contract_min=Decimal("1"),
        contract_max=Decimal("1000000"),
        price_tick=Decimal("0.01"),
    )
    envelope = _envelope(
        preview=_preview(
            market=MarketType.PERPETUAL,
            leverage=Decimal("2"),
            budget=Decimal("100"),
            futures_execution_terms=terms,
        )
    )
    identity = _identity(
        leg_type=OrderLegType.TARGET,
        side=OrderSide.SELL,
        price="110",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:cancel-futures-target-filled")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.PERPETUAL,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=terms.quanto_multiplier,
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    event_time = Decimal(str(envelope.preview.created_at.timestamp()))
    raw_fill = FuturesFill(
        fill_id="6001",
        order_id="9001",
        contract=envelope.symbol,
        size=Decimal("-2"),
        price=Decimal("109"),
        fee=Decimal("0.01"),
        create_time=event_time,
    )
    normalized_fill = NormalizedGateFill(
        gate_trade_id="6001",
        quantity=Decimal("2"),
        price=Decimal("109"),
        fee_amount=Decimal("0.01"),
        fee_currency="USDT",
        event_time=event_time,
    )
    snapshot = GateAuthoritativeOrderSnapshot.build(
        gate_order_id="9001",
        client_text=identity.client_text,
        venue_state=VenueOrderState.FILLED,
        requested_venue_quantity=Decimal("2"),
        cumulative_venue_fill=Decimal("2"),
        left_venue_quantity=Decimal(0),
        fills=(normalized_fill,),
        finish_as="filled",
        observed_at=envelope.preview.created_at,
    )

    class Client(RecordingGateClient):
        async def cancel_futures_order(
            self,
            order: object,
            **kwargs: object,
        ) -> FuturesOrderSubmission:
            assert kwargs["identity"] is mutation.identity
            assert kwargs["gate_order_id"] == "9001"
            assert getattr(order, "reduce_only") is True
            return FuturesOrderSubmission(
                outcome=GateSubmissionOutcome.RECONCILED_TERMINAL,
                snapshot=snapshot,
                state=FuturesOrderReconciliationState.RECONCILED,
                order_id="9001",
                fill_ids=("6001",),
                finish_as="filled",
                fills=(raw_fill,),
                order_size=Decimal("-2"),
                order_left=Decimal(0),
                position_size=Decimal(0),
            )

    sender = gate_sender.ManualGateSender(
        payload_store=Store(envelope),
        client=cast(GateRestClient, Client()),
    )
    message = replace(
        _message(envelope),
        kind=gate_sender.OutboxKind.GATE_CANCEL,
        exchange_order_id=mutation.exchange_order_id,
        submission_sequence=2,
        exposure_increasing=False,
    )

    receipt = await sender.send(
        message,
        payload_fingerprint=None,
        capability=_mint_order_authority(),
    )

    assert receipt.gate_order_result is not None
    assert receipt.gate_order_result.gate_order_id == "9001"
    assert receipt.gate_order_result.venue_state is VenueOrderState.FILLED
    assert receipt.gate_order_result.cumulative_fill == Decimal("2")
    assert receipt.gate_order_result.order_left == 0
    assert receipt.gate_order_result.finish_as == "filled"


async def test_gate_client_cancels_exact_futures_trigger_parent() -> None:
    request = trigger_request()
    gate, transport = trigger_client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "9001",
                    status="finished",
                    finish_as="cancelled",
                ),
            )
        ]
    )

    result = await gate.cancel_futures_trigger(
        "9001",
        capability=TRIGGER_CAPABILITY,
        request_expiry_ms=TRIGGER_EXPIRY_MS,
    )

    assert result.state is TriggerReconciliationState.FAILED
    assert result.parent_id == "9001"
    assert result.parent_finish_as == "cancelled"
    assert len(transport.requests) == 1
    assert transport.requests[0].method == "DELETE"
    assert transport.requests[0].path == "/futures/usdt/price_orders/9001"


async def test_dispatcher_recovers_unknown_cancel_by_read_without_second_delete() -> None:
    cancel = replace(
        dispatcher_pending_message(),
        kind=gate_sender.OutboxKind.GATE_CANCEL,
        exposure_increasing=False,
    )
    repository = InMemoryOutboxRepository((cancel,))
    original = await repository.claim_next(
        "crashed-worker",
        now=DISPATCH_T0,
        lease=timedelta(seconds=30),
    )
    assert original is not None
    assert (
        await repository.prepare_unknown_in_flight(
            original,
            current_authority=DISPATCH_AUTHORITY,
            now=DISPATCH_T0,
            fixed_request_expiry=DISPATCH_T0 + timedelta(seconds=30),
        )
        is not None
    )
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(DISPATCH_AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="recovery-worker",
        clock=lambda: DISPATCH_T0 + timedelta(seconds=31),
    )

    outcome = await dispatcher.dispatch_once(capability=DISPATCH_CAPABILITY)

    assert outcome is DispatchOutcome.ACKED
    assert sender.calls == 0
    assert sender.reconcile_calls == 1


async def test_trigger_reconciliation_reads_parent_without_reposting() -> None:
    terms = FuturesExecutionTerms(
        symbol="SYN_USDT",
        metadata_hash=METADATA_HASH,
        quanto_multiplier=Decimal("0.001"),
        contract_quantum=Decimal("1"),
        contract_min=Decimal("1"),
        contract_max=Decimal("1000000"),
        price_tick=Decimal("0.01"),
    )
    envelope = _envelope(
        preview=_preview(
            market=MarketType.PERPETUAL,
            leverage=Decimal("2"),
            budget=Decimal("100"),
            futures_execution_terms=terms,
        )
    )
    identity = _identity(
        leg_type=OrderLegType.STOP,
        side=OrderSide.SELL,
        price="90",
        quantity="2",
    )
    mutation = gate_sender.PersistedGateMutation(
        payload_ref=envelope.payload_ref,
        exchange_order_id=str(
            uuid5(NAMESPACE_URL, "money-pipe:test:reconcile-protection-stop")
        ),
        intent_id=envelope.intent_id,
        market=MarketType.PERPETUAL,
        symbol=envelope.symbol,
        direction=PositionDirection.LONG,
        identity=identity,
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=terms.quanto_multiplier,
        gate_order_id="9001",
    )

    class Store(PayloadStore):
        async def get_mutation(
            self,
            exchange_order_id: str,
        ) -> gate_sender.PersistedGateMutation | None:
            assert exchange_order_id == mutation.exchange_order_id
            return mutation

    class Client(RecordingGateClient):
        def __init__(self) -> None:
            super().__init__()
            self.result = TriggerSubmission(
                TriggerReconciliationState.PARENT_OPEN,
                "9001",
                None,
            )

        async def resolve_trigger(self, parent_id: str) -> TriggerSubmission:
            assert parent_id == "9001"
            return self.result

    client = Client()
    reader = gate_sender.ManualGateOrderReader(
        payload_store=Store(envelope),
        client=cast(GateRestClient, client),
    )
    observed = await reader.read_order(
        ReconciliationContext(
            exchange_order_id=mutation.exchange_order_id,
            gate_order_id="9001",
            client_text=identity.client_text,
            prior_submission_outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            requested_venue_quantity=Decimal("2"),
            venue_quantity_unit=VenueQuantityUnit.CONTRACT,
            quanto_multiplier=terms.quanto_multiplier,
            payload_ref=envelope.payload_ref,
            submission_sequence=2,
            request_started_at=envelope.preview.created_at,
            fixed_request_expiry=envelope.preview.created_at
            + timedelta(seconds=30),
        )
    )
    client.result = TriggerSubmission(
        TriggerReconciliationState.CHILD_OPEN,
        "9001",
        "7001",
        fill_ids=("6001",),
        parent_finish_as="succeeded",
        fills=(
            FuturesFill(
                fill_id="6001",
                order_id="7001",
                contract=envelope.symbol,
                size=Decimal("-1"),
                price=Decimal("89"),
                fee=Decimal("0.01"),
                create_time=Decimal(
                    str(envelope.preview.created_at.timestamp())
                ),
            ),
        ),
        order_size=Decimal("-2"),
        order_left=Decimal("-1"),
        position_size=Decimal("1"),
    )
    partial = await reader.read_order(
        ReconciliationContext(
            exchange_order_id=mutation.exchange_order_id,
            gate_order_id="9001",
            client_text=identity.client_text,
            prior_submission_outcome=GateSubmissionOutcome.RECONCILED_OPEN,
            requested_venue_quantity=Decimal("2"),
            venue_quantity_unit=VenueQuantityUnit.CONTRACT,
            quanto_multiplier=terms.quanto_multiplier,
            payload_ref=envelope.payload_ref,
            submission_sequence=2,
            request_started_at=envelope.preview.created_at,
            fixed_request_expiry=envelope.preview.created_at
            + timedelta(seconds=30),
        )
    )

    assert observed.outcome is GateSubmissionOutcome.RECONCILED_OPEN
    assert observed.snapshot is not None
    assert observed.snapshot.gate_order_id == "9001"
    assert observed.snapshot.venue_state is VenueOrderState.WORKING
    assert partial.outcome is GateSubmissionOutcome.RECONCILED_PARTIAL
    assert partial.snapshot is not None
    assert partial.snapshot.cumulative_venue_fill == Decimal("1")
    assert client.created == []


async def test_spot_protection_resize_keeps_stop_only_and_no_open_exit_attempt() -> None:
    envelope = _envelope()
    session = FakeSession()
    intent = _intent_row(_intent(envelope))
    first = ProtectionPlan(
        generation=1,
        desired_quantity=Decimal("2"),
        target_quantities=(Decimal("2"),),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        reduce_only=False,
        create_before_cancel=False,
    )
    resized = ProtectionPlan(
        generation=1,
        desired_quantity=Decimal("3"),
        target_quantities=(Decimal("3"),),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        reduce_only=False,
        create_before_cancel=True,
    )

    await _persist_protection_order_plan(
        cast(Any, session),
        intent=intent,
        envelope=envelope,
        plan=first,
        now=envelope.preview.created_at,
    )
    await _persist_protection_order_plan(
        cast(Any, session),
        intent=intent,
        envelope=envelope,
        plan=resized,
        now=envelope.preview.created_at + timedelta(seconds=1),
    )

    legs = [row for row in session.added if isinstance(row, OrderLegRow)]
    attempts = [
        row for row in session.added if isinstance(row, ExitAttemptRow)
    ]
    assert len([row for row in legs if row.leg_type == "STOP"]) == 2
    assert len([row for row in legs if row.leg_type == "TARGET"]) == 0
    assert len(attempts) == 2
    assert all(attempt.state == "ARMED" for attempt in attempts)
    assert not any(attempt.state == "OPEN" for attempt in attempts)
