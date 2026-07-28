"""Durable acknowledged-order reconciliation contracts."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.domain.enums import VenueQuantityUnit
from money_pipe.execution.gate_result import (
    GateAuthoritativeOrderSnapshot,
    GateOrderReadResult,
    GateSubmissionOutcome,
    GateOrderDisposition,
    GateOrderResult,
    NormalizedGateFill,
    VenueOrderState,
)
from money_pipe.execution.dispatcher import SendResult
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    InMemoryOutboxRepository,
    OutboxKind,
    OutboxMessage,
)
from money_pipe.execution.reconciliation import (
    InMemoryOrderReconciliationRepository,
    OrderReconciler,
    ReconciliationContext,
    StaleReconciliationClaimError,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 29, tzinfo=UTC)
ORDER_ID = "7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4"
CLIENT_TEXT = "t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa"


def context() -> ReconciliationContext:
    return ReconciliationContext(
        exchange_order_id=ORDER_ID,
        gate_order_id="99887766",
        client_text=CLIENT_TEXT,
        prior_submission_outcome=GateSubmissionOutcome.RECONCILED_OPEN,
        requested_venue_quantity=Decimal("2"),
        venue_quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal("1"),
    )


def fill(fill_id: str, quantity: str, event_time: str) -> NormalizedGateFill:
    return NormalizedGateFill(
        gate_trade_id=fill_id,
        quantity=Decimal(quantity),
        price=Decimal("10"),
        fee_amount=Decimal("0"),
        fee_currency="USDT",
        event_time=Decimal(event_time),
    )


def snapshot(
    state: VenueOrderState,
    fills: tuple[NormalizedGateFill, ...],
    *,
    finish_as: str | None = None,
    observed_at: datetime = NOW,
) -> GateAuthoritativeOrderSnapshot:
    cumulative = sum((item.quantity for item in fills), start=Decimal(0))
    return GateAuthoritativeOrderSnapshot.build(
        gate_order_id="99887766",
        client_text=CLIENT_TEXT,
        venue_state=state,
        requested_venue_quantity=Decimal("2"),
        cumulative_venue_fill=cumulative,
        left_venue_quantity=Decimal("2") - cumulative,
        fills=fills,
        finish_as=finish_as,
        observed_at=observed_at,
    )


def read_result(snapshot_value: GateAuthoritativeOrderSnapshot) -> GateOrderReadResult:
    outcome = {
        VenueOrderState.WORKING: GateSubmissionOutcome.RECONCILED_OPEN,
        VenueOrderState.PARTIALLY_FILLED: GateSubmissionOutcome.RECONCILED_PARTIAL,
    }.get(snapshot_value.venue_state, GateSubmissionOutcome.RECONCILED_TERMINAL)
    return GateOrderReadResult(outcome=outcome, snapshot=snapshot_value)


class Reader:
    def __init__(self, results: tuple[GateOrderReadResult, ...]) -> None:
        self.results = iter(results)
        self.calls: list[ReconciliationContext] = []
        self.post_calls = 0

    async def read_order(self, observed: ReconciliationContext) -> GateOrderReadResult:
        self.calls.append(observed)
        return next(self.results)


async def test_acked_open_order_accepts_late_partial_then_full_fill_without_post() -> None:
    first_fill = fill("101", "1", "1700000000")
    second_fill = fill("102", "1", "1700000001")
    partial = snapshot(VenueOrderState.PARTIALLY_FILLED, (first_fill,))
    full = snapshot(
        VenueOrderState.FILLED,
        (first_fill, second_fill),
        finish_as="filled",
        observed_at=NOW + timedelta(seconds=1),
    )
    repository = InMemoryOrderReconciliationRepository(((context(), NOW),))
    reader = Reader((read_result(partial), read_result(full), read_result(full)))
    moments = iter((NOW, NOW + timedelta(seconds=1), NOW + timedelta(seconds=12)))
    reconciler = OrderReconciler(
        repository=repository,
        reader=reader,
        owner="worker-a",
        clock=lambda: next(moments),
        poll_after=timedelta(seconds=1),
        fill_stability_window=timedelta(seconds=10),
    )

    first = await reconciler.reconcile_once()
    second = await reconciler.reconcile_once()
    third = await reconciler.reconcile_once()

    assert first is not None and first.new_fill_ids == ("101",)
    assert second is not None and second.new_fill_ids == ("102",)
    assert second.venue_state is VenueOrderState.FILLED
    assert second.completed is False
    assert third is not None and third.new_fill_ids == ()
    assert third.completed is True
    assert reader.post_calls == 0


async def test_read_unavailable_defers_without_changing_prior_submission_outcome() -> None:
    repository = InMemoryOrderReconciliationRepository(((context(), NOW),))
    reader = Reader(
        (
            GateOrderReadResult(
                outcome=GateSubmissionOutcome.READ_UNAVAILABLE,
                error_label="GATE_READ_UNAVAILABLE",
            ),
        )
    )
    reconciler = OrderReconciler(
        repository=repository,
        reader=reader,
        owner="worker-a",
        clock=lambda: NOW,
    )

    assert await reconciler.reconcile_once() is None
    state = await repository.row_state(ORDER_ID)
    assert (
        state.context.prior_submission_outcome
        is GateSubmissionOutcome.RECONCILED_OPEN
    )
    assert state.last_error_label == "GATE_READ_UNAVAILABLE"
    assert state.next_poll_at == NOW + timedelta(seconds=5)


async def test_reconciliation_merge_rejects_stale_fence_without_mutation() -> None:
    repository = InMemoryOrderReconciliationRepository(((context(), NOW),))
    stale = await repository.claim_next(
        "worker-a",
        now=NOW,
        lease=timedelta(seconds=1),
    )
    assert stale is not None
    current = await repository.claim_next(
        "worker-b",
        now=NOW + timedelta(seconds=2),
        lease=timedelta(seconds=30),
    )
    assert current is not None
    observed = snapshot(VenueOrderState.PARTIALLY_FILLED, (fill("101", "1", "1"),))

    with pytest.raises(
        StaleReconciliationClaimError,
        match="stale_reconciliation_claim",
    ):
        await repository.merge_snapshot(
            stale,
            observed,
            now=NOW + timedelta(seconds=2),
            poll_after=timedelta(seconds=1),
            fill_stability_window=timedelta(seconds=10),
        )

    state = await repository.row_state(ORDER_ID)
    assert state.fill_ids == ()
    assert state.fencing_token == current.fencing_token


async def test_cancelled_order_waits_for_stability_and_repeated_snapshot_hash() -> None:
    cancelled = snapshot(
        VenueOrderState.CANCELLED,
        (fill("101", "1", "1"),),
        finish_as="cancelled",
    )
    repository = InMemoryOrderReconciliationRepository(((context(), NOW),))
    first = await repository.claim_next(
        "worker-a",
        now=NOW,
        lease=timedelta(seconds=30),
    )
    assert first is not None
    first_result = await repository.merge_snapshot(
        first,
        cancelled,
        now=NOW,
        poll_after=timedelta(seconds=1),
        fill_stability_window=timedelta(seconds=10),
    )
    second = await repository.claim_next(
        "worker-a",
        now=NOW + timedelta(seconds=11),
        lease=timedelta(seconds=30),
    )
    assert second is not None
    second_result = await repository.merge_snapshot(
        second,
        cancelled,
        now=NOW + timedelta(seconds=11),
        poll_after=timedelta(seconds=1),
        fill_stability_window=timedelta(seconds=10),
    )

    assert first_result.completed is False
    assert second_result.completed is True


async def test_websocket_hint_only_advances_next_poll_at() -> None:
    repository = InMemoryOrderReconciliationRepository(
        ((context(), NOW + timedelta(seconds=30)),)
    )

    await repository.websocket_hint(
        ORDER_ID,
        hinted_at=NOW + timedelta(seconds=1),
    )

    state = await repository.row_state(ORDER_ID)
    assert state.next_poll_at == NOW + timedelta(seconds=1)
    assert state.fill_ids == ()
    assert state.last_snapshot_hash is None


async def test_acked_open_result_is_scheduled_instead_of_treated_as_terminal() -> None:
    reconciliation = InMemoryOrderReconciliationRepository(
        ((context(), NOW + timedelta(minutes=5)),)
    )
    authority = AuthorityEpochs("sha256:" + "a" * 64, 1, 1)
    message = OutboxMessage.pending(
        outbox_id="018f1e2d-3c4b-7a69-8f01-000000000001",
        intent_id="018f1e2d-3c4b-7a69-8f02-000000000001",
        idempotency_key="logical:reconciliation-open",
        kind=OutboxKind.GATE_ORDER,
        payload_ref="payload:018f1e2d-3c4b-7a69-8f03-000000000001",
        exposure_increasing=True,
        authority=authority,
        created_at=NOW,
        next_retry_at=NOW,
        exchange_order_id=ORDER_ID,
    )
    outbox = InMemoryOutboxRepository(
        (message,),
        reconciliation_scheduler=reconciliation,
    )
    claim = await outbox.claim_next(
        "worker-a",
        now=NOW,
        lease=timedelta(seconds=30),
    )
    assert claim is not None
    assert (
        await outbox.prepare_unknown_in_flight(
            claim,
            current_authority=authority,
            now=NOW,
            fixed_request_expiry=NOW + timedelta(seconds=20),
        )
        is not None
    )
    result = GateOrderResult.build(
        exchange_order_id=ORDER_ID,
        client_text=CLIENT_TEXT,
        logical_submission_hash="sha256:" + "b" * 64,
        gate_order_id="99887766",
        venue_state=VenueOrderState.WORKING,
        requested_venue_quantity=Decimal("2"),
        cumulative_venue_fill=Decimal("0"),
        order_left_venue_quantity=Decimal("2"),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal("1"),
        fills=(),
        costs=(),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    await outbox.acknowledge(
        claim,
        SendResult(
            external_reference=result.result_hash,
            gate_order_result=result,
        ),
        now=NOW,
    )

    state = await reconciliation.row_state(ORDER_ID)
    assert state.next_poll_at == NOW
    assert state.completed_at is None
