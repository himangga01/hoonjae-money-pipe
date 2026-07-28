"""Exact sealed-payload to Gate sender contracts."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import NAMESPACE_URL, uuid5

import pytest
from tests.unit.execution.test_pre_send import (
    AUTHORITY,
    INTENT_ID,
    METADATA_HASH,
    NOW,
    PAYLOAD_REF,
    _envelope,
    _preview,
)

from money_pipe.domain.enums import MarketType
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.exchange.gate.client import (
    GateDefinitiveRejectionError,
    GateRestClient,
    GateUnknownOutcomeError,
)
from money_pipe.exchange.gate.models import (
    FuturesOrder,
    FuturesOrderReconciliationState,
    FuturesOrderSubmission,
    SpotFill,
    SpotOrder,
    SpotOrderReconciliationState,
    SpotOrderSubmission,
)
from money_pipe.exchange.gate.signing import GateSigningError
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.execution.gate_result import (
    GateOrderDisposition,
    GateOrderResult,
    GateVenueState,
    NormalizedGateFill,
)
from money_pipe.execution.gate_sender import (
    ManualGateLeg,
    ManualGateSender,
    ManualGateSenderError,
    VerifiedManualGatePlan,
    build_manual_gate_plan,
    manual_exchange_order_id,
    manual_leg_id,
)
from money_pipe.execution.identity import LogicalSubmissionIdentity
from money_pipe.execution.outbox import AuthorityEpochs, OutboxKind, OutboxMessage, OutboxState
from money_pipe.execution.pre_send import ManualPreSendEnvelope, PreSendError
from money_pipe.risk.preview import TradingEnvironment

pytestmark = pytest.mark.unit


class PayloadStore:
    def __init__(self, envelope: ManualPreSendEnvelope | None) -> None:
        self.envelope = envelope
        self.calls: list[str] = []

    async def get(self, payload_ref: str) -> ManualPreSendEnvelope | None:
        self.calls.append(payload_ref)
        return self.envelope


class RecordingGateClient:
    def __init__(self, *, ambiguous: bool = False) -> None:
        self.ambiguous = ambiguous
        self.created: list[tuple[object, object, object, int]] = []
        self.reconciled: list[tuple[object, object, object, int]] = []

    async def create_spot_order(
        self,
        order: object,
        *,
        identity: object,
        capability: object,
        request_expiry_ms: int,
    ) -> SpotOrderSubmission:
        self.created.append((order, identity, capability, request_expiry_ms))
        state = (
            SpotOrderReconciliationState.AMBIGUOUS
            if self.ambiguous
            else SpotOrderReconciliationState.SUBMITTED
        )
        return SpotOrderSubmission(state, None if self.ambiguous else str(9001 + len(self.created)))

    async def reconcile_spot_order(
        self,
        order: object,
        *,
        identity: object,
        sent_at: object,
        request_expiry_ms: int,
    ) -> SpotOrderSubmission:
        self.reconciled.append((order, identity, sent_at, request_expiry_ms))
        if self.ambiguous:
            return SpotOrderSubmission(SpotOrderReconciliationState.AMBIGUOUS, None)
        assert isinstance(order, SpotOrder)
        return SpotOrderSubmission(
            SpotOrderReconciliationState.ORDER_OPEN,
            str(8001 + len(self.reconciled)),
            status="open",
            order_amount=order.amount,
            order_left=order.amount,
            filled_base=Decimal(0),
            filled_quote=Decimal(0),
        )

    async def create_futures_order(self, *args: object, **kwargs: object) -> FuturesOrderSubmission:
        self.created.append(
            (
                args[0],
                kwargs["identity"],
                kwargs["capability"],
                kwargs["request_expiry_ms"],
            )
        )
        state = (
            FuturesOrderReconciliationState.AMBIGUOUS
            if self.ambiguous
            else FuturesOrderReconciliationState.SUBMITTED
        )
        return FuturesOrderSubmission(
            state,
            None if self.ambiguous else str(7001 + len(self.created)),
        )

    async def reconcile_futures_order(
        self,
        *args: object,
        **kwargs: object,
    ) -> FuturesOrderSubmission:
        self.reconciled.append(
            (
                args[0],
                kwargs["identity"],
                kwargs["sent_at"],
                kwargs["request_expiry_ms"],
            )
        )
        if self.ambiguous:
            return FuturesOrderSubmission(FuturesOrderReconciliationState.AMBIGUOUS, None)
        order = args[0]
        assert isinstance(order, FuturesOrder)
        return FuturesOrderSubmission(
            FuturesOrderReconciliationState.ORDER_OPEN,
            str(6001 + len(self.reconciled)),
            order_size=order.size,
            order_left=order.size,
            position_size=Decimal(0),
        )


def _message(
    envelope: ManualPreSendEnvelope | None = None,
    *,
    sequence: int = 0,
    exchange_order_id: str | None = None,
    request_started_at: datetime | None = NOW,
) -> OutboxMessage:
    payload = envelope or _envelope()
    leg = build_manual_gate_plan(payload).legs[sequence]
    pending = OutboxMessage.pending(
        outbox_id="018f1e2d-3c4b-7a69-b005-000000000001",
        intent_id=payload.intent_id,
        idempotency_key=f"manual:{payload.intent_id}",
        kind=OutboxKind.GATE_ORDER,
        payload_ref=payload.payload_ref,
        exposure_increasing=True,
        authority=payload.authority,
        created_at=NOW,
        next_retry_at=NOW,
        exchange_order_id=(
            manual_exchange_order_id(leg.identity)
            if exchange_order_id is None
            else exchange_order_id
        ),
        submission_sequence=sequence,
    )
    return replace(
        pending,
        state=OutboxState.UNKNOWN_IN_FLIGHT,
        claim_owner="worker-a",
        claim_until=NOW + timedelta(seconds=30),
        fencing_token=1,
        attempt=1,
        fixed_request_expiry=NOW + timedelta(seconds=30),
        request_started_at=request_started_at,
    )


def _sender(
    *,
    envelope: ManualPreSendEnvelope | None = None,
    client: RecordingGateClient | None = None,
) -> tuple[ManualGateSender, PayloadStore, RecordingGateClient]:
    payload = envelope or _envelope()
    store = PayloadStore(payload)
    resolved_client = client or RecordingGateClient()
    sender = ManualGateSender(
        payload_store=store,
        client=cast(GateRestClient, resolved_client),
    )
    return sender, store, resolved_client


def test_gate_plan_deterministically_binds_every_spot_entry_and_identity() -> None:
    envelope = _envelope()

    first = build_manual_gate_plan(envelope)
    second = build_manual_gate_plan(envelope)

    assert first == second
    assert first.payload_ref == PAYLOAD_REF
    assert first.intent_id == INTENT_ID
    assert first.envelope_fingerprint == envelope.fingerprint
    assert first.plan_hash.startswith("sha256:")
    assert len(first.legs) == len(envelope.preview.entry_quantities) == 2
    assert tuple(leg.index for leg in first.legs) == (0, 1)
    assert len({leg.identity.client_text for leg in first.legs}) == 2
    assert tuple(manual_leg_id(leg.identity) for leg in first.legs) == tuple(
        str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:manual-leg:" + leg.identity.full_hash,
            )
        )
        for leg in first.legs
    )
    assert tuple(manual_exchange_order_id(leg.identity) for leg in first.legs) == tuple(
        str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:manual-exchange-order:" + leg.identity.full_hash,
            )
        )
        for leg in first.legs
    )
    assert tuple(leg.identity.submission.leg_index for leg in first.legs) == (0, 1)
    assert all(leg.spot_order is not None for leg in first.legs)
    assert all(leg.futures_order is None for leg in first.legs)
    assert tuple(leg.spot_order.amount for leg in first.legs if leg.spot_order) == (
        envelope.preview.entry_quantities
    )
    assert (
        sum(
            (leg.spot_order.fee_quote for leg in first.legs if leg.spot_order),
            start=envelope.preview.estimated_fee * 0,
        )
        == envelope.preview.estimated_fee
    )


async def test_sender_loads_exact_envelope_and_submits_exactly_one_durable_leg() -> None:
    envelope = _envelope()
    sender, store, client = _sender(envelope=envelope)
    capability = _mint_order_authority()

    receipt = await sender.send(
        _message(envelope),
        payload_fingerprint=envelope.fingerprint,
        capability=capability,
    )

    assert receipt.external_reference.startswith("sha256:")
    assert store.calls == [PAYLOAD_REF]
    assert len(client.created) == 1
    assert all(call[2] is capability for call in client.created)
    expected_expiry = int((NOW + timedelta(seconds=30)).timestamp() * 1_000)
    assert all(call[3] == expected_expiry for call in client.created)
    assert receipt.gate_order_result is not None
    assert receipt.external_reference == receipt.gate_order_result.result_hash
    assert receipt.gate_order_result.exchange_order_id == _message().exchange_order_id

    second_receipt = await sender.send(
        _message(envelope, sequence=1),
        payload_fingerprint=envelope.fingerprint,
        capability=capability,
    )
    assert len(client.created) == 2
    assert client.created[0][1] != client.created[1][1]
    assert second_receipt.gate_order_result is not None
    assert (
        receipt.gate_order_result.logical_submission_hash
        != second_receipt.gate_order_result.logical_submission_hash
    )


async def test_restart_reconcile_is_read_only_and_acks_only_one_complete_plan() -> None:
    sender, _, client = _sender()

    matches = await sender.reconcile(_message())

    assert len(matches) == 1
    assert matches[0].external_reference.startswith("sha256:")
    assert client.created == []
    assert len(client.reconciled) == 1
    assert client.reconciled[0][2] == NOW

    ambiguous_sender, _, ambiguous_client = _sender(client=RecordingGateClient(ambiguous=True))
    assert await ambiguous_sender.reconcile(_message()) == ()
    assert ambiguous_client.created == []


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        (
            lambda message: replace(message, kind=OutboxKind.GATE_CANCEL),
            "manual_gate_outbox_required",
        ),
        (
            lambda message: replace(
                message,
                payload_ref="payload:018f1e2d-3c4b-7a69-b099-000000000001",
            ),
            "manual_gate_payload_mismatch",
        ),
        (
            lambda message: replace(message, fixed_request_expiry=None),
            "fixed_request_expiry_required",
        ),
        (
            lambda message: replace(message, request_started_at=None),
            "request_started_at_required",
        ),
        (
            lambda message: replace(message, submission_sequence=1),
            "manual_gate_exchange_order_mismatch",
        ),
        (
            lambda message: replace(
                message,
                exchange_order_id="018f1e2d-3c4b-7a69-b099-000000000001",
            ),
            "manual_gate_exchange_order_mismatch",
        ),
    ],
)
async def test_sender_rejects_cross_bound_or_incomplete_outbox(
    mutation: Callable[[OutboxMessage], OutboxMessage],
    code: str,
) -> None:
    envelope = _envelope()
    sender, _, _ = _sender(envelope=envelope)
    message = mutation(_message(envelope))

    with pytest.raises(ManualGateSenderError, match=code):
        await sender.send(
            message,
            payload_fingerprint=envelope.fingerprint,
            capability=_mint_order_authority(),
        )


async def test_sender_rejects_missing_payload_fingerprint_and_ambiguous_write() -> None:
    envelope = _envelope()
    missing = ManualGateSender(
        payload_store=PayloadStore(None),
        client=cast(GateRestClient, RecordingGateClient()),
    )
    with pytest.raises(ManualGateSenderError, match="manual_gate_payload_not_found"):
        await missing.send(
            _message(envelope),
            payload_fingerprint=envelope.fingerprint,
            capability=_mint_order_authority(),
        )

    sender, _, _ = _sender(client=RecordingGateClient(ambiguous=True))
    with pytest.raises(TimeoutError, match="manual_gate_outcome_unknown"):
        await sender.send(
            _message(envelope),
            payload_fingerprint=envelope.fingerprint,
            capability=_mint_order_authority(),
        )

    wrong_authority = AuthorityEpochs(AUTHORITY.execution_attestation_id, 99, 99)
    with pytest.raises(PreSendError, match="envelope_preview_mismatch"):
        build_manual_gate_plan(replace(envelope, authority=wrong_authority))


def test_gate_plan_and_leg_boundaries_fail_closed() -> None:
    plan = build_manual_gate_plan(_envelope())
    leg = plan.legs[0]

    with pytest.raises(ManualGateSenderError, match="nonnegative_gate_leg_index_required"):
        ManualGateLeg(-1, leg.identity, leg.spot_order, None)
    with pytest.raises(ManualGateSenderError, match="logical_submission_identity_required"):
        ManualGateLeg(
            0,
            cast(LogicalSubmissionIdentity, object()),
            leg.spot_order,
            None,
        )
    with pytest.raises(ManualGateSenderError, match="single_gate_order_dto_required"):
        ManualGateLeg(0, leg.identity, None, None)

    invalid_plans: tuple[tuple[str, str, tuple[ManualGateLeg, ...], str], ...] = (
        ("", plan.plan_hash, plan.legs, "canonical_envelope_fingerprint_required"),
        (plan.envelope_fingerprint, "", plan.legs, "canonical_gate_plan_hash_required"),
        (plan.envelope_fingerprint, plan.plan_hash, (), "gate_plan_legs_required"),
        (
            plan.envelope_fingerprint,
            plan.plan_hash,
            (replace(plan.legs[0], index=1), *plan.legs[1:]),
            "canonical_gate_leg_order_required",
        ),
    )
    for fingerprint, plan_hash, legs, code in invalid_plans:
        with pytest.raises(ManualGateSenderError, match=code):
            VerifiedManualGatePlan(
                plan.payload_ref,
                plan.intent_id,
                fingerprint,
                plan_hash,
                legs,
            )


def test_gate_plan_rejects_wrong_invalid_and_live_envelopes() -> None:
    with pytest.raises(ManualGateSenderError, match="manual_pre_send_envelope_required"):
        build_manual_gate_plan(cast(ManualPreSendEnvelope, object()))

    incomplete = object.__new__(ManualPreSendEnvelope)
    with pytest.raises(ManualGateSenderError, match="manual_pre_send_envelope_invalid"):
        build_manual_gate_plan(incomplete)

    live = _envelope(preview=_preview(environment=TradingEnvironment.LIVE, live_locked=False))
    with pytest.raises(ManualGateSenderError, match="testnet_gate_plan_required"):
        build_manual_gate_plan(live)


async def test_futures_plan_send_and_read_only_reconcile_use_exact_signed_sizes() -> None:
    terms = FuturesExecutionTerms(
        symbol="SYN_USDT",
        metadata_hash=METADATA_HASH,
        quanto_multiplier=Decimal("0.0001"),
        contract_quantum=Decimal("1"),
        contract_min=Decimal("1"),
        contract_max=Decimal("1000000000"),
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
    sender, _, client = _sender(envelope=envelope)

    receipt = await sender.send(
        _message(envelope),
        payload_fingerprint=envelope.fingerprint,
        capability=_mint_order_authority(),
    )
    matches = await sender.reconcile(_message(envelope))

    assert receipt.external_reference.startswith("sha256:")
    assert len(matches) == 1
    created_orders = [call[0] for call in client.created]
    assert all(isinstance(order, FuturesOrder) for order in created_orders)
    assert [order.size for order in created_orders if isinstance(order, FuturesOrder)] == [
        envelope.preview.venue_entry_quantities[0]
    ]
    assert (
        envelope.preview.venue_entry_quantities[0]
        != envelope.preview.economic_base_entry_quantities[0]
    )
    plan_leg = build_manual_gate_plan(envelope).legs[0]
    assert (
        plan_leg.identity.submission.quantized_quantity
        == envelope.preview.venue_entry_quantities[0]
    )
    assert len(client.reconciled) == 1

    ambiguous, _, _ = _sender(
        envelope=envelope,
        client=RecordingGateClient(ambiguous=True),
    )
    assert await ambiguous.reconcile(_message(envelope)) == ()


async def test_sender_masks_payload_store_and_gate_unknown_failures() -> None:
    class BrokenPayloadStore(PayloadStore):
        async def get(self, payload_ref: str) -> ManualPreSendEnvelope | None:
            del payload_ref
            raise OSError("synthetic-private-storage-detail")

    class UnknownGateClient(RecordingGateClient):
        async def create_spot_order(
            self,
            order: object,
            *,
            identity: object,
            capability: object,
            request_expiry_ms: int,
        ) -> SpotOrderSubmission:
            del order, identity, capability, request_expiry_ms
            raise GateUnknownOutcomeError("synthetic-private-gate-detail")

    envelope = _envelope()
    broken = ManualGateSender(
        payload_store=BrokenPayloadStore(envelope),
        client=cast(GateRestClient, RecordingGateClient()),
    )
    with pytest.raises(ManualGateSenderError, match="manual_gate_payload_unavailable"):
        await broken.send(
            _message(envelope),
            payload_fingerprint=envelope.fingerprint,
            capability=_mint_order_authority(),
        )

    unknown = ManualGateSender(
        payload_store=PayloadStore(envelope),
        client=cast(GateRestClient, UnknownGateClient()),
    )
    with pytest.raises(TimeoutError, match="manual_gate_outcome_unknown"):
        await unknown.send(
            _message(envelope),
            payload_fingerprint=envelope.fingerprint,
            capability=_mint_order_authority(),
        )


def test_gate_order_result_hashes_exact_normalized_fills() -> None:
    fill = NormalizedGateFill(
        gate_trade_id="7001",
        quantity=Decimal("0.25"),
        price=Decimal("100"),
        fee_amount=Decimal("0.025"),
        fee_currency="USDT",
        event_time=Decimal("1784246400.125"),
    )

    result = GateOrderResult.build(
        exchange_order_id="7929dcd2-4fae-5c88-abba-9ac3cc64c8be",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "a" * 64,
        gate_order_id="9001",
        venue_state=GateVenueState.FAILED,
        requested_quantity=Decimal("1"),
        cumulative_fill=Decimal("0.25"),
        order_left=Decimal("0.75"),
        fills=(fill,),
        finish_as="cancelled",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    assert result.fill_ids == ("7001",)
    assert result.average_fill_price == Decimal("100")
    assert result.result_hash.startswith("sha256:")
    assert replace(result, result_hash=result.result_hash) == result


def test_gate_order_result_rejects_noncanonical_economics_and_hash() -> None:
    result = GateOrderResult.build(
        exchange_order_id="7929dcd2-4fae-5c88-abba-9ac3cc64c8be",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "a" * 64,
        gate_order_id=None,
        venue_state=GateVenueState.HTTP_REJECTED,
        requested_quantity=Decimal("1"),
        cumulative_fill=Decimal("0"),
        order_left=Decimal("1"),
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )

    with pytest.raises(ValueError, match="canonical_gate_result_hash_required"):
        replace(result, result_hash="sha256:" + "0" * 64)
    with pytest.raises(ValueError, match="gate_result_quantity_balance_required"):
        replace(result, order_left=Decimal("0.5"))


@pytest.mark.parametrize(
    ("error", "venue_state"),
    [
        (
            GateDefinitiveRejectionError("gate_request_rejected"),
            GateVenueState.HTTP_REJECTED,
        ),
        (
            GateSigningError("future_request_expiry_ms_required"),
            GateVenueState.SIGNING_REJECTED,
        ),
    ],
)
async def test_definitive_http_and_local_signing_rejections_are_zero_fill_results(
    error: Exception,
    venue_state: GateVenueState,
) -> None:
    class RejectingClient(RecordingGateClient):
        async def create_spot_order(self, *args: object, **kwargs: object) -> SpotOrderSubmission:
            del args, kwargs
            raise error

    sender, _, _ = _sender(client=RejectingClient())

    receipt = await sender.send(
        _message(),
        payload_fingerprint=_envelope().fingerprint,
        capability=_mint_order_authority(),
    )

    assert receipt.gate_order_result is not None
    assert receipt.gate_order_result.venue_state is venue_state
    assert receipt.gate_order_result.disposition is GateOrderDisposition.REJECTED
    assert receipt.gate_order_result.cumulative_fill == 0
    assert receipt.gate_order_result.gate_order_id is None


@pytest.mark.parametrize("partial", [False, True])
async def test_failed_gate_order_is_rejected_only_when_authoritative_fill_is_zero(
    partial: bool,
) -> None:
    class FailedClient(RecordingGateClient):
        async def create_spot_order(
            self,
            order: object,
            *,
            identity: object,
            capability: object,
            request_expiry_ms: int,
        ) -> SpotOrderSubmission:
            del capability, request_expiry_ms
            assert isinstance(order, SpotOrder)
            assert isinstance(identity, LogicalSubmissionIdentity)
            amount = order.amount / 2 if partial else Decimal(0)
            fills = (
                (
                    SpotFill(
                        fill_id="7001",
                        order_id="9001",
                        symbol=order.symbol,
                        side=identity.submission.side,
                        amount=amount,
                        price=order.price,
                        fee=Decimal("0.01"),
                        fee_currency="USDT",
                        create_time=Decimal(str(NOW.timestamp())),
                    ),
                )
                if partial
                else ()
            )
            return SpotOrderSubmission(
                SpotOrderReconciliationState.FAILED,
                "9001",
                fill_ids=tuple(fill.fill_id for fill in fills),
                status="cancelled",
                fills=fills,
                order_amount=order.amount,
                order_left=order.amount - amount,
                filled_base=amount,
                filled_quote=amount * order.price,
            )

    sender, _, _ = _sender(client=FailedClient())
    receipt = await sender.send(
        _message(),
        payload_fingerprint=_envelope().fingerprint,
        capability=_mint_order_authority(),
    )

    assert receipt.gate_order_result is not None
    expected = GateOrderDisposition.ACCEPTED if partial else GateOrderDisposition.REJECTED
    assert receipt.gate_order_result.disposition is expected
    assert receipt.gate_order_result.average_fill_price == (
        _envelope().preview.effective_entries[0] if partial else None
    )
