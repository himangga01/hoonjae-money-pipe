"""Execution lifecycle, evidence, ownership, and restart-boundary tests."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from threading import RLock
from typing import Any, cast

import pytest

from money_pipe.execution import models as execution_models
from money_pipe.execution import state_machine as sm
from money_pipe.execution.models import (
    ExchangeOrder,
    ExchangeOrderState,
    Fill,
    FillState,
    IntentState,
    OrderIntent,
    OrderLeg,
    OrderLegState,
    VenueOrderState,
)

T0 = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)


def intent(state: IntentState = IntentState.PERSISTED) -> OrderIntent:
    return OrderIntent(
        intent_id="intent-1",
        correlation_id="correlation-1",
        state=state,
        version=0,
        updated_at=T0,
    )


def leg(
    state: OrderLegState = OrderLegState.WORKING,
    *,
    intent_id: str = "intent-1",
) -> OrderLeg:
    return OrderLeg(
        leg_id="leg-1",
        intent_id=intent_id,
        state=state,
        requested_quantity=Decimal("2.5"),
        filled_quantity=Decimal("0"),
        updated_at=T0,
    )


def order(
    state: ExchangeOrderState = ExchangeOrderState.WORKING,
    *,
    intent_id: str = "intent-1",
    leg_id: str = "leg-1",
) -> ExchangeOrder:
    return ExchangeOrder(
        exchange_order_id="order-1",
        intent_id=intent_id,
        leg_id=leg_id,
        state=state,
        version=0,
        cumulative_fill=Decimal("0"),
        updated_at=T0,
    )


def fill(*, trade_id: str = "trade-1", quantity: str = "1.25") -> Fill:
    return Fill(
        environment="TESTNET",
        hashed_account="sha256:account",
        gate_trade_id=trade_id,
        exchange_order_id="order-1",
        intent_id="intent-1",
        leg_id="leg-1",
        state=FillState.RECORDED,
        quantity=Decimal(quantity),
        price=Decimal("100.50"),
        occurred_at=T0 + timedelta(seconds=1),
        received_at=T0 + timedelta(seconds=2),
    )


def registered_machine(
    intent_state: IntentState = IntentState.PERSISTED,
    *,
    leg_state: OrderLegState = OrderLegState.WORKING,
    order_state: ExchangeOrderState = ExchangeOrderState.WORKING,
) -> tuple[sm.ExecutionStateMachine, OrderLeg, ExchangeOrder]:
    machine = sm.ExecutionStateMachine(intent(intent_state))
    registered_leg = leg(leg_state)
    registered_order = order(order_state)
    machine.register_leg(registered_leg)
    machine.register_order(registered_order)
    return machine, registered_leg, registered_order


def resume_evidence(
    machine: sm.ExecutionStateMachine,
    *,
    approval_id: str = "approval-1",
    reconciliation_id: str = "reconciliation-1",
) -> sm.ResumeEvidence:
    reconciled_at = machine.intent.updated_at + timedelta(seconds=1)
    authoritative_revision = machine.record_authoritative_reconciliation(
        reconciliation_id,
        occurred_at=reconciled_at,
    )
    return sm.ResumeEvidence(
        reconciliation_id=reconciliation_id,
        approval_id=approval_id,
        intent_id=machine.intent.intent_id,
        paused_intent_version=machine.intent.version,
        authoritative_revision=authoritative_revision,
        reconciled_at=reconciled_at,
        approved_at=machine.intent.updated_at + timedelta(seconds=2),
        expires_at=machine.intent.updated_at + timedelta(seconds=10),
    )


def test_intent_accepts_only_documented_lifecycle_transitions() -> None:
    machine = sm.ExecutionStateMachine(intent())

    machine.transition_intent(IntentState.SUBMITTING, occurred_at=T0 + timedelta(seconds=1))
    machine.transition_intent(IntentState.WORKING, occurred_at=T0 + timedelta(seconds=2))
    machine.transition_intent(IntentState.PARTIALLY_FILLED, occurred_at=T0 + timedelta(seconds=3))
    machine.transition_intent(IntentState.CANCELLING, occurred_at=T0 + timedelta(seconds=4))
    machine.transition_intent(IntentState.CANCELLED, occurred_at=T0 + timedelta(seconds=5))

    assert machine.intent.state is IntentState.CANCELLED
    assert machine.intent.version == 5
    assert machine.intent.updated_at == T0 + timedelta(seconds=5)


@pytest.mark.parametrize(
    "target",
    [IntentState.PAUSED, IntentState.FAILED, IntentState.LATCHED_CRITICAL],
)
def test_completed_intent_remains_nonterminal_and_accepts_safety_transitions(
    target: IntentState,
) -> None:
    machine = sm.ExecutionStateMachine(intent(IntentState.COMPLETED))

    machine.transition_intent(target, occurred_at=T0 + timedelta(seconds=1))

    assert machine.intent.state is target


def test_illegal_intent_transition_fails_closed_without_mutating_state() -> None:
    machine = sm.ExecutionStateMachine(intent())

    with pytest.raises(sm.InvalidStateTransition, match="invalid_intent_transition"):
        machine.transition_intent(IntentState.COMPLETED, occurred_at=T0 + timedelta(seconds=1))

    assert machine.intent == intent()


def test_paused_resume_requires_fresh_reconciliation_and_single_use_approval() -> None:
    machine = sm.ExecutionStateMachine(intent(IntentState.WORKING))
    machine.transition_intent(IntentState.PAUSED, occurred_at=T0 + timedelta(seconds=1))
    paused = replace(machine.intent)

    with pytest.raises(sm.ResumeEvidenceError, match="resume_evidence_required"):
        machine.transition_intent(IntentState.VALIDATED, occurred_at=T0 + timedelta(seconds=4))
    assert machine.intent == paused

    evidence = resume_evidence(machine)
    machine.transition_intent(
        IntentState.VALIDATED,
        occurred_at=T0 + timedelta(seconds=4),
        resume_evidence=evidence,
    )
    machine.transition_intent(IntentState.PAUSED, occurred_at=T0 + timedelta(seconds=5))
    reused = resume_evidence(machine, reconciliation_id="reconciliation-2")

    with pytest.raises(sm.ResumeEvidenceError, match="resume_approval_already_consumed"):
        machine.transition_intent(
            IntentState.VALIDATED,
            occurred_at=T0 + timedelta(seconds=8),
            resume_evidence=reused,
        )
    assert machine.intent.state is IntentState.PAUSED


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ({"intent_id": "other-intent"}, "resume_evidence_intent_mismatch"),
        ({"paused_intent_version": 999}, "resume_evidence_version_mismatch"),
        ({"reconciled_at": T0}, "resume_reconciliation_stale"),
        ({"expires_at": T0 + timedelta(seconds=3)}, "resume_approval_expired"),
    ],
)
def test_paused_resume_rejects_stale_or_mismatched_evidence_without_mutation(
    mutation: dict[str, Any],
    error: str,
) -> None:
    machine = sm.ExecutionStateMachine(intent(IntentState.WORKING))
    machine.transition_intent(IntentState.PAUSED, occurred_at=T0 + timedelta(seconds=1))
    evidence = replace(resume_evidence(machine), **mutation)
    paused = replace(machine.intent)

    with pytest.raises(sm.ResumeEvidenceError, match=error):
        machine.transition_intent(
            IntentState.VALIDATED,
            occurred_at=T0 + timedelta(seconds=4),
            resume_evidence=evidence,
        )
    assert machine.intent == paused


@pytest.mark.parametrize("event_kind", ["fill", "order_update", "reconciliation"])
def test_paused_authoritative_event_invalidates_preexisting_resume_evidence(
    event_kind: str,
) -> None:
    machine, _, registered_order = registered_machine(IntentState.WORKING)
    machine.transition_intent(IntentState.PAUSED, occurred_at=T0 + timedelta(seconds=1))
    evidence = resume_evidence(machine)
    evidence_revision = evidence.authoritative_revision

    if event_kind == "fill":
        machine.apply_fill(
            replace(
                fill(),
                occurred_at=T0 + timedelta(seconds=4),
                received_at=T0 + timedelta(seconds=4),
            )
        )
    elif event_kind == "order_update":
        machine.apply_order_update(
            registered_order,
            sm.OrderUpdate(
                exchange_order_id="order-1",
                exchange_update_id="update-after-evidence",
                exchange_version=1,
                state=VenueOrderState.PARTIALLY_FILLED,
                cumulative_fill=Decimal("0.25"),
                occurred_at=T0 + timedelta(seconds=4),
            ),
        )
    else:
        machine.record_authoritative_reconciliation(
            "reconciliation-2",
            occurred_at=T0 + timedelta(seconds=4),
        )

    assert machine.authoritative_revision == evidence_revision + 1
    restarted = sm.ExecutionStateMachine.from_snapshot(machine.snapshot())
    with pytest.raises(
        sm.ResumeEvidenceError,
        match="resume_authoritative_revision_mismatch",
    ):
        restarted.transition_intent(
            IntentState.VALIDATED,
            occurred_at=T0 + timedelta(seconds=5),
            resume_evidence=evidence,
        )
    assert restarted.intent.state is IntentState.PAUSED


def test_transition_timestamps_cannot_regress() -> None:
    machine = sm.ExecutionStateMachine(intent())

    with pytest.raises(sm.InvalidStateTransition, match="timestamp_regression"):
        machine.transition_intent(IntentState.SUBMITTING, occurred_at=T0 - timedelta(seconds=1))
    assert machine.intent == intent()


def test_lifecycle_enum_types_cannot_cross_state_machine_boundaries() -> None:
    machine = sm.ExecutionStateMachine(intent())

    with pytest.raises(sm.InvalidStateTransition, match="invalid_intent_transition"):
        machine.transition_intent(
            cast(IntentState, ExchangeOrderState.FAILED),
            occurred_at=T0 + timedelta(seconds=1),
        )

    assert machine.intent == intent()


def test_leg_and_exchange_order_states_reject_illegal_and_regressive_transitions() -> None:
    machine = sm.ExecutionStateMachine(intent())
    registered_leg = leg(OrderLegState.PLANNED)
    registered_order = order(ExchangeOrderState.CREATED)
    machine.register_leg(registered_leg)
    machine.register_order(registered_order)
    machine.transition_leg(
        registered_leg,
        OrderLegState.SUBMITTING,
        occurred_at=T0 + timedelta(seconds=1),
    )
    machine.transition_order(
        registered_order,
        ExchangeOrderState.SUBMITTING,
        occurred_at=T0 + timedelta(seconds=1),
    )

    with pytest.raises(sm.InvalidStateTransition, match="invalid_order_transition"):
        machine.transition_order(
            registered_order,
            ExchangeOrderState.FILLED,
            occurred_at=T0 + timedelta(seconds=2),
        )
    with pytest.raises(sm.InvalidStateTransition, match="timestamp_regression"):
        machine.transition_leg(
            registered_leg,
            OrderLegState.WORKING,
            occurred_at=T0,
        )
    with pytest.raises(sm.InvalidStateTransition, match="timestamp_regression"):
        machine.transition_order(
            registered_order,
            ExchangeOrderState.WORKING,
            occurred_at=T0,
        )

    assert registered_order.state is ExchangeOrderState.SUBMITTING
    assert registered_leg.state is OrderLegState.SUBMITTING


def test_registration_identity_and_stale_entity_conflicts_fail_closed() -> None:
    machine = sm.ExecutionStateMachine(intent())
    registered_leg = leg()
    assert machine.register_leg(registered_leg) is True
    assert machine.register_leg(registered_leg) is False
    with pytest.raises(sm.ExecutionOwnershipError, match="leg_identity_conflict"):
        machine.register_leg(replace(registered_leg, requested_quantity=Decimal("3")))
    with pytest.raises(sm.ExecutionOwnershipError, match="leg_intent_ownership_mismatch"):
        machine.register_leg(replace(registered_leg, leg_id="foreign-leg", intent_id="other"))

    registered_order = order()
    assert machine.register_order(registered_order) is True
    assert machine.register_order(registered_order) is False
    with pytest.raises(sm.ExecutionOwnershipError, match="order_identity_conflict"):
        machine.register_order(replace(registered_order, cumulative_fill=Decimal("1")))
    with pytest.raises(sm.ExecutionOwnershipError, match="order_intent_ownership_mismatch"):
        machine.register_order(
            replace(registered_order, exchange_order_id="foreign-order", intent_id="other")
        )
    with pytest.raises(sm.ExecutionOwnershipError, match="order_leg_not_registered"):
        machine.register_order(
            replace(registered_order, exchange_order_id="missing-leg-order", leg_id="missing")
        )

    with pytest.raises(sm.ExecutionOwnershipError, match="leg_not_registered"):
        machine.transition_leg(
            replace(registered_leg, leg_id="missing"),
            OrderLegState.PARTIALLY_FILLED,
            occurred_at=T0 + timedelta(seconds=1),
        )
    with pytest.raises(sm.ExecutionOwnershipError, match="stale_leg_state"):
        machine.transition_leg(
            replace(registered_leg, requested_quantity=Decimal("3")),
            OrderLegState.PARTIALLY_FILLED,
            occurred_at=T0 + timedelta(seconds=1),
        )
    with pytest.raises(sm.ExecutionOwnershipError, match="order_not_registered"):
        machine.transition_order(
            replace(registered_order, exchange_order_id="missing"),
            ExchangeOrderState.PARTIALLY_FILLED,
            occurred_at=T0 + timedelta(seconds=1),
        )
    with pytest.raises(sm.ExecutionOwnershipError, match="stale_order_state"):
        machine.transition_order(
            replace(registered_order, cumulative_fill=Decimal("1")),
            ExchangeOrderState.PARTIALLY_FILLED,
            occurred_at=T0 + timedelta(seconds=1),
        )


def test_fill_requires_registered_matching_order_and_leg_ownership() -> None:
    machine = sm.ExecutionStateMachine(intent())

    with pytest.raises(sm.ExecutionOwnershipError, match="fill_order_not_registered"):
        machine.apply_fill(fill())
    assert machine.fill_count == 0

    machine.register_leg(leg())
    machine.register_leg(replace(leg(), leg_id="other-leg"))
    machine.register_order(order())
    with pytest.raises(sm.ExecutionOwnershipError, match="order_leg_ownership_mismatch"):
        machine.apply_fill(replace(fill(), leg_id="other-leg"))
    assert machine.fill_count == 0


def test_fill_rejects_missing_leg_and_foreign_intent_without_mutation() -> None:
    machine, _, _ = registered_machine()

    with pytest.raises(sm.ExecutionOwnershipError, match="fill_leg_not_registered"):
        machine.apply_fill(replace(fill(), leg_id="missing-leg"))
    with pytest.raises(sm.ExecutionOwnershipError, match="fill_intent_mismatch"):
        machine.apply_fill(replace(fill(), intent_id="other-intent"))

    assert machine.fill_count == 0


def test_terminal_late_fill_moves_intent_to_explicit_safe_state() -> None:
    cancelled, _, _ = registered_machine(IntentState.CANCELLED)
    completed, _, _ = registered_machine(IntentState.COMPLETED)

    assert cancelled.apply_fill(fill()) is True
    assert cancelled.intent.state is IntentState.PAUSED
    assert completed.apply_fill(fill()) is True
    assert completed.intent.state is IntentState.EXITING
    assert cancelled.filled_quantity == Decimal("1.25")
    assert completed.filled_quantity == Decimal("1.25")


def test_late_fill_latches_failed_intent_and_preserves_existing_latch() -> None:
    failed, _, _ = registered_machine(IntentState.FAILED)
    latched, _, _ = registered_machine(IntentState.LATCHED_CRITICAL)

    assert failed.apply_fill(fill()) is True
    assert failed.intent.state is IntentState.LATCHED_CRITICAL
    assert latched.apply_fill(fill()) is True
    assert latched.intent.state is IntentState.LATCHED_CRITICAL


def test_fill_against_terminal_order_or_leg_pauses_nonterminal_intent() -> None:
    terminal_order, _, _ = registered_machine(
        IntentState.WORKING,
        order_state=ExchangeOrderState.CANCELLED,
    )
    terminal_leg, _, _ = registered_machine(
        IntentState.WORKING,
        leg_state=OrderLegState.CANCELLED,
    )

    terminal_order.apply_fill(fill())
    terminal_leg.apply_fill(fill())

    assert terminal_order.intent.state is IntentState.PAUSED
    assert terminal_leg.intent.state is IntentState.PAUSED


def test_order_event_dedupe_is_version_aware_and_later_version_is_applied() -> None:
    machine, _, registered_order = registered_machine()
    partial = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-1",
        exchange_version=1,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=Decimal("1.25"),
        occurred_at=T0 + timedelta(seconds=1),
    )
    completed = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-2",
        exchange_version=2,
        state=VenueOrderState.FILLED,
        cumulative_fill=Decimal("2.5"),
        occurred_at=T0 + timedelta(seconds=2),
    )

    assert machine.apply_order_update(registered_order, partial) is True
    assert machine.apply_order_update(registered_order, partial) is False
    assert machine.apply_order_update(registered_order, completed) is True
    assert registered_order.state is ExchangeOrderState.FILLED
    assert registered_order.version == 2
    assert registered_order.cumulative_fill == Decimal("2.5")


def test_local_order_lifecycle_is_separate_from_authoritative_venue_history() -> None:
    machine, _, registered_order = registered_machine()
    machine.apply_order_update(
        registered_order,
        sm.OrderUpdate(
            exchange_order_id="order-1",
            exchange_update_id="update-1",
            exchange_version=1,
            state=VenueOrderState.PARTIALLY_FILLED,
            cumulative_fill=Decimal("1.25"),
            occurred_at=T0 + timedelta(seconds=1),
        ),
    )
    machine.transition_order(
        registered_order,
        ExchangeOrderState.CANCELLING,
        occurred_at=T0 + timedelta(seconds=2),
    )

    snapshot = machine.snapshot()
    assert snapshot.orders[0].state is ExchangeOrderState.CANCELLING
    assert isinstance(snapshot.orders[0].venue_state, execution_models.VenueOrderState)
    assert snapshot.orders[0].venue_state is VenueOrderState.PARTIALLY_FILLED
    restored = sm.ExecutionStateMachine.from_snapshot(snapshot)
    assert restored.snapshot() == snapshot


@pytest.mark.parametrize(
    ("state", "cumulative_fill"),
    [
        (VenueOrderState.WORKING, Decimal("2")),
        (VenueOrderState.FILLED, Decimal("1")),
    ],
)
def test_snapshot_rejects_authoritative_state_or_cumulative_history_regression(
    state: VenueOrderState,
    cumulative_fill: Decimal,
) -> None:
    machine, _, registered_order = registered_machine()
    for update in (
        sm.OrderUpdate(
            exchange_order_id="order-1",
            exchange_update_id="update-1",
            exchange_version=1,
            state=VenueOrderState.PARTIALLY_FILLED,
            cumulative_fill=Decimal("1.25"),
            occurred_at=T0 + timedelta(seconds=1),
        ),
        sm.OrderUpdate(
            exchange_order_id="order-1",
            exchange_update_id="update-2",
            exchange_version=2,
            state=VenueOrderState.FILLED,
            cumulative_fill=Decimal("2"),
            occurred_at=T0 + timedelta(seconds=2),
        ),
    ):
        machine.apply_order_update(registered_order, update)
    snapshot = machine.snapshot()
    corrupt_update = replace(
        snapshot.order_updates[-1],
        state=state,
        cumulative_fill=cumulative_fill,
    )
    corrupt_order = replace(
        snapshot.orders[0],
        venue_state=state,
        cumulative_fill=cumulative_fill,
    )
    corrupt = replace(
        snapshot,
        orders=(corrupt_order,),
        order_updates=(*snapshot.order_updates[:-1], corrupt_update),
    )

    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_order_history_invalid"):
        sm.ExecutionStateMachine.from_snapshot(corrupt)


@pytest.mark.parametrize(
    ("current_state", "current_fill", "prior_state", "prior_fill"),
    [
        (
            VenueOrderState.FILLED,
            Decimal("2"),
            VenueOrderState.CANCELLED,
            Decimal("1"),
        ),
        (
            VenueOrderState.PARTIALLY_FILLED,
            Decimal("1"),
            VenueOrderState.PARTIALLY_FILLED,
            Decimal("2"),
        ),
    ],
)
def test_snapshot_rejects_prior_history_that_cannot_reach_current_order_atomically(
    current_state: VenueOrderState,
    current_fill: Decimal,
    prior_state: VenueOrderState,
    prior_fill: Decimal,
) -> None:
    machine, _, _ = registered_machine()
    base = machine.snapshot()
    current_order = replace(
        base.orders[0],
        state=ExchangeOrderState(current_state.value),
        version=2,
        cumulative_fill=current_fill,
        updated_at=T0 + timedelta(seconds=2),
        venue_state=current_state,
    )
    prior_update = sm.OrderUpdate(
        exchange_order_id=current_order.exchange_order_id,
        exchange_update_id="update-1",
        exchange_version=1,
        state=prior_state,
        cumulative_fill=prior_fill,
        occurred_at=T0 + timedelta(seconds=1),
    )
    corrupt = replace(
        base,
        orders=(current_order,),
        order_updates=(prior_update,),
        authoritative_revision=1,
    )
    before = deepcopy(corrupt)

    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_order_history_invalid"):
        sm.ExecutionStateMachine.from_snapshot(corrupt)

    assert corrupt == before


@pytest.mark.parametrize(
    ("current_version", "current_fill", "update_version", "update_fill", "error"),
    [
        (1, Decimal("1"), 2, Decimal("2"), "snapshot_order_update_version_invalid"),
        (2, Decimal("2"), 2, Decimal("1"), "snapshot_order_version_conflict"),
        (2, Decimal("2"), 2, Decimal("3"), "snapshot_order_version_conflict"),
    ],
)
def test_snapshot_version_bounds_and_same_version_conflicts_are_atomic(
    current_version: int,
    current_fill: Decimal,
    update_version: int,
    update_fill: Decimal,
    error: str,
) -> None:
    machine, _, _ = registered_machine()
    base = machine.snapshot()
    current_order = replace(
        base.orders[0],
        state=ExchangeOrderState.PARTIALLY_FILLED,
        version=current_version,
        cumulative_fill=current_fill,
        venue_state=VenueOrderState.PARTIALLY_FILLED,
    )
    update = sm.OrderUpdate(
        exchange_order_id=current_order.exchange_order_id,
        exchange_update_id="update-boundary",
        exchange_version=update_version,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=update_fill,
        occurred_at=T0 + timedelta(seconds=1),
    )
    corrupt = replace(
        base,
        orders=(current_order,),
        order_updates=(update,),
        authoritative_revision=1,
    )
    before = deepcopy(corrupt)

    with pytest.raises(sm.CorruptSnapshotError, match=error):
        sm.ExecutionStateMachine.from_snapshot(corrupt)

    assert corrupt == before


def test_snapshot_accepts_monotonic_prior_and_identical_current_version_payloads() -> None:
    machine, _, _ = registered_machine()
    base = machine.snapshot()
    current_order = replace(
        base.orders[0],
        state=ExchangeOrderState.FILLED,
        version=2,
        cumulative_fill=Decimal("2"),
        updated_at=T0 + timedelta(seconds=2),
        venue_state=VenueOrderState.FILLED,
    )
    updates = (
        sm.OrderUpdate(
            exchange_order_id=current_order.exchange_order_id,
            exchange_update_id="update-1",
            exchange_version=1,
            state=VenueOrderState.PARTIALLY_FILLED,
            cumulative_fill=Decimal("1"),
            occurred_at=T0 + timedelta(seconds=1),
        ),
        sm.OrderUpdate(
            exchange_order_id=current_order.exchange_order_id,
            exchange_update_id="update-2",
            exchange_version=2,
            state=VenueOrderState.FILLED,
            cumulative_fill=Decimal("2"),
            occurred_at=T0 + timedelta(seconds=2),
        ),
    )
    durable = replace(
        base,
        orders=(current_order,),
        order_updates=updates,
        authoritative_revision=2,
    )

    assert sm.ExecutionStateMachine.from_snapshot(durable).snapshot() == durable


def test_same_exchange_version_with_conflicting_payload_requires_reconciliation() -> None:
    machine, _, registered_order = registered_machine()
    first = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-1",
        exchange_version=1,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=Decimal("1.25"),
        occurred_at=T0 + timedelta(seconds=1),
    )
    conflict = replace(
        first,
        exchange_update_id="update-2",
        cumulative_fill=Decimal("1.5"),
        occurred_at=T0 + timedelta(seconds=2),
    )
    machine.apply_order_update(registered_order, first)
    before = machine.snapshot()

    with pytest.raises(
        sm.OrderVersionConflictError,
        match="order_version_conflict_reconciliation_required",
    ):
        machine.apply_order_update(registered_order, conflict)
    assert machine.snapshot() == before


def test_order_update_identity_conflict_and_fill_regression_fail_closed() -> None:
    machine, _, registered_order = registered_machine()
    first = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-1",
        exchange_version=1,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=Decimal("1.25"),
        occurred_at=T0 + timedelta(seconds=1),
    )
    machine.apply_order_update(registered_order, first)
    before = machine.snapshot()

    with pytest.raises(
        sm.OrderVersionConflictError,
        match="order_update_identity_conflict_reconciliation_required",
    ):
        machine.apply_order_update(
            registered_order,
            replace(first, occurred_at=T0 + timedelta(seconds=2)),
        )
    with pytest.raises(sm.InvalidStateTransition, match="order_fill_regression"):
        machine.apply_order_update(
            registered_order,
            replace(
                first,
                exchange_update_id="update-2",
                exchange_version=2,
                cumulative_fill=Decimal("1"),
                occurred_at=T0 + timedelta(seconds=2),
            ),
        )
    with pytest.raises(sm.ExecutionOwnershipError, match="order_update_order_mismatch"):
        machine.apply_order_update(
            registered_order,
            replace(
                first,
                exchange_order_id="other-order",
                exchange_update_id="foreign-update",
            ),
        )
    assert machine.snapshot() == before


def test_same_exchange_version_with_same_payload_is_restart_safe_noop() -> None:
    machine, _, registered_order = registered_machine()
    first = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-1",
        exchange_version=1,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=Decimal("1.25"),
        occurred_at=T0 + timedelta(seconds=1),
    )
    equivalent = replace(
        first,
        exchange_update_id="update-2",
        occurred_at=T0 + timedelta(seconds=2),
    )

    assert machine.apply_order_update(registered_order, first) is True
    assert machine.apply_order_update(registered_order, equivalent) is False
    restarted = sm.ExecutionStateMachine.from_snapshot(machine.snapshot())
    assert restarted.apply_order_update(registered_order, equivalent) is False


def test_higher_authoritative_order_version_applies_despite_older_timestamp() -> None:
    machine, _, registered_order = registered_machine()
    update = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-1",
        exchange_version=1,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=Decimal("1.25"),
        occurred_at=T0 - timedelta(seconds=1),
    )
    assert machine.apply_order_update(registered_order, update) is True
    assert registered_order.state is ExchangeOrderState.PARTIALLY_FILLED
    assert registered_order.venue_state is VenueOrderState.PARTIALLY_FILLED
    assert registered_order.updated_at == T0
    assert machine.intent.state is IntentState.PAUSED
    assert machine.clock_skew_count == 1
    assert sm.ExecutionStateMachine.from_snapshot(machine.snapshot()).clock_skew_count == 1


def test_later_lower_authoritative_version_is_preserved_and_pauses_with_clear_anomaly() -> None:
    machine, _, registered_order = registered_machine()
    current = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-2",
        exchange_version=2,
        state=VenueOrderState.FILLED,
        cumulative_fill=Decimal("2"),
        occurred_at=T0 + timedelta(seconds=1),
    )
    late = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-1",
        exchange_version=1,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=Decimal("1"),
        occurred_at=T0 + timedelta(seconds=2),
    )

    assert machine.apply_order_update(registered_order, current) is True
    assert machine.apply_order_update(registered_order, late) is False
    assert machine.authoritative_revision == 2
    assert machine.intent.state is IntentState.PAUSED
    assert machine.clock_skew_count == 1
    snapshot = machine.snapshot()
    assert snapshot.clock_skew_event_ids == frozenset(
        {"ORDER_VERSION_REGRESSION:order-1:update-1:1"}
    )
    assert sm.ExecutionStateMachine.from_snapshot(snapshot).snapshot() == snapshot


def test_new_identity_for_known_lower_version_is_also_a_regression_incident() -> None:
    machine, _, registered_order = registered_machine()
    first = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-1",
        exchange_version=1,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=Decimal("1"),
        occurred_at=T0 + timedelta(seconds=1),
    )
    machine.apply_order_update(registered_order, first)
    machine.apply_order_update(
        registered_order,
        sm.OrderUpdate(
            exchange_order_id="order-1",
            exchange_update_id="update-2",
            exchange_version=2,
            state=VenueOrderState.FILLED,
            cumulative_fill=Decimal("2"),
            occurred_at=T0 + timedelta(seconds=2),
        ),
    )

    assert (
        machine.apply_order_update(
            registered_order,
            replace(
                first,
                exchange_update_id="update-1-replayed",
                occurred_at=T0 + timedelta(seconds=3),
            ),
        )
        is False
    )
    assert machine.intent.state is IntentState.PAUSED
    assert machine.snapshot().clock_skew_event_ids == frozenset(
        {"ORDER_VERSION_REGRESSION:order-1:update-1-replayed:1"}
    )


def test_contradictory_late_order_version_cannot_poison_restart_history() -> None:
    machine, _, registered_order = registered_machine()
    machine.apply_order_update(
        registered_order,
        sm.OrderUpdate(
            exchange_order_id="order-1",
            exchange_update_id="update-2",
            exchange_version=2,
            state=VenueOrderState.FILLED,
            cumulative_fill=Decimal("2"),
            occurred_at=T0 + timedelta(seconds=2),
        ),
    )
    before = machine.snapshot()

    with pytest.raises(
        sm.OrderVersionConflictError,
        match="order_history_conflict_reconciliation_required",
    ):
        machine.apply_order_update(
            registered_order,
            sm.OrderUpdate(
                exchange_order_id="order-1",
                exchange_update_id="update-1",
                exchange_version=1,
                state=VenueOrderState.CANCELLED,
                cumulative_fill=Decimal("1"),
                occurred_at=T0 + timedelta(seconds=1),
            ),
        )

    assert machine.snapshot() == before
    assert sm.ExecutionStateMachine.from_snapshot(before).snapshot() == before


@pytest.mark.parametrize(
    "mutation",
    [
        {"quantity": Decimal("1.5")},
        {"quantity": Decimal("1.250")},
        {"price": Decimal("101")},
        {"exchange_order_id": "other-order"},
        {"leg_id": "other-leg"},
        {"occurred_at": T0},
        {"received_at": T0 + timedelta(seconds=3)},
    ],
)
def test_same_fill_identity_with_conflicting_payload_requires_reconciliation(
    mutation: dict[str, Any],
) -> None:
    machine, _, _ = registered_machine()
    first = fill()
    machine.apply_fill(first)
    before = machine.snapshot()

    with pytest.raises(
        sm.FillIdentityConflictError,
        match="fill_identity_conflict_reconciliation_required",
    ):
        machine.apply_fill(replace(first, **mutation))
    assert machine.snapshot() == before


def test_fill_identity_duplicate_is_atomic_noop_under_concurrency() -> None:
    machine, _, _ = registered_machine()
    duplicate = fill()

    assert isinstance(machine._lock, type(RLock()))
    with ThreadPoolExecutor(max_workers=16) as executor:
        results = list(executor.map(machine.apply_fill, [duplicate] * 64))

    assert results.count(True) == 1
    assert results.count(False) == 63
    assert machine.filled_quantity == Decimal("1.25")
    assert machine.fill_count == 1


def test_fill_totals_are_exact_under_low_ambient_decimal_precision() -> None:
    machine, _, _ = registered_machine()
    large = fill(quantity="1e30")
    unit = replace(fill(quantity="1"), gate_trade_id="trade-2")
    expected = Decimal("1000000000000000000000000000001")

    with localcontext() as context:
        context.prec = 4
        machine.apply_fill(large)
        machine.apply_fill(unit)

    snapshot = machine.snapshot()
    assert machine.filled_quantity == expected
    assert snapshot.legs[0].filled_quantity == expected


def test_snapshot_fill_recalculation_is_exact_under_low_ambient_precision() -> None:
    machine, _, _ = registered_machine()
    base = machine.snapshot()
    large = fill(quantity="1e30")
    unit = replace(fill(quantity="1"), gate_trade_id="trade-2")
    expected = Decimal("1000000000000000000000000000001")
    durable = replace(
        base,
        legs=(replace(base.legs[0], filled_quantity=expected),),
        fills=(large, unit),
        authoritative_revision=2,
        filled_quantity=expected,
    )

    with localcontext() as context:
        context.prec = 4
        restored = sm.ExecutionStateMachine.from_snapshot(durable)

    assert restored.snapshot() == durable


def test_execution_decimal_input_bounds_are_exact_and_zero_is_representation_safe() -> None:
    assert fill(quantity="9" * 32).quantity == Decimal("9" * 32)
    assert replace(fill(), price=Decimal("1e10000")).price == Decimal("1e10000")
    assert replace(fill(), price=Decimal("1e-10000")).price == Decimal("1e-10000")
    assert replace(leg(), filled_quantity=Decimal("0e-10000000")).filled_quantity.is_zero()

    with pytest.raises(ValueError, match="decimal_precision_out_of_range"):
        fill(quantity="9" * 33)
    for value in (Decimal("1e10001"), Decimal("1e-10001")):
        with pytest.raises(ValueError, match="decimal_magnitude_out_of_range"):
            replace(fill(), price=value)


def test_fill_arithmetic_failure_rolls_back_the_entire_event() -> None:
    machine, _, _ = registered_machine()
    huge = fill(quantity="8" * 32)
    machine.apply_fill(huge)
    before = machine.snapshot()

    with pytest.raises(sm.ExecutionArithmeticError, match="fill_total_out_of_range"):
        machine.apply_fill(replace(huge, gate_trade_id="trade-2"))
    assert machine.snapshot() == before


def test_restart_snapshot_preserves_fill_and_resume_dedupe() -> None:
    machine, _, _ = registered_machine()
    duplicate = fill()
    machine.apply_fill(duplicate)
    machine.transition_intent(IntentState.PAUSED, occurred_at=T0 + timedelta(seconds=3))
    evidence = resume_evidence(machine)
    machine.transition_intent(
        IntentState.VALIDATED,
        occurred_at=T0 + timedelta(seconds=7),
        resume_evidence=evidence,
    )
    machine.transition_intent(IntentState.PAUSED, occurred_at=T0 + timedelta(seconds=8))
    restarted = sm.ExecutionStateMachine.from_snapshot(machine.snapshot())

    assert restarted.apply_fill(duplicate) is False
    with pytest.raises(sm.ResumeEvidenceError, match="resume_approval_already_consumed"):
        restarted.transition_intent(
            IntentState.VALIDATED,
            occurred_at=T0 + timedelta(seconds=11),
            resume_evidence=resume_evidence(
                restarted,
                reconciliation_id="reconciliation-2",
            ),
        )


def test_reconciliation_identity_and_resume_authority_fail_closed() -> None:
    active = sm.ExecutionStateMachine(intent())
    with pytest.raises(sm.ResumeEvidenceError, match="paused_reconciliation_required"):
        active.record_authoritative_reconciliation(
            "reconciliation-1",
            occurred_at=T0 + timedelta(seconds=1),
        )

    paused = sm.ExecutionStateMachine(intent(IntentState.PAUSED))
    evidence = resume_evidence(paused)
    assert (
        paused.record_authoritative_reconciliation(
            evidence.reconciliation_id,
            occurred_at=evidence.reconciled_at,
        )
        == evidence.authoritative_revision
    )
    with pytest.raises(sm.ResumeEvidenceError, match="reconciliation_identity_conflict"):
        paused.record_authoritative_reconciliation(
            evidence.reconciliation_id,
            occurred_at=evidence.reconciled_at + timedelta(seconds=1),
        )
    with pytest.raises(sm.ResumeEvidenceError, match="resume_reconciliation_watermark_mismatch"):
        paused.transition_intent(
            IntentState.VALIDATED,
            occurred_at=evidence.approved_at + timedelta(seconds=1),
            resume_evidence=replace(evidence, reconciliation_id="unknown-reconciliation"),
        )
    with pytest.raises(sm.ResumeEvidenceError, match="resume_approval_not_yet_valid"):
        paused.transition_intent(
            IntentState.VALIDATED,
            occurred_at=evidence.reconciled_at,
            resume_evidence=evidence,
        )
    with pytest.raises(sm.ResumeEvidenceError, match="unexpected_resume_evidence"):
        active.transition_intent(
            IntentState.SUBMITTING,
            occurred_at=T0 + timedelta(seconds=1),
            resume_evidence=evidence,
        )


def test_from_snapshot_rejects_corrupt_numeric_and_relationship_state() -> None:
    machine, _, _ = registered_machine()
    machine.apply_fill(fill())
    snapshot = machine.snapshot()

    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_filled_quantity_invalid"):
        sm.ExecutionStateMachine.from_snapshot(replace(snapshot, filled_quantity=Decimal("NaN")))
    broken_order = replace(snapshot.orders[0], leg_id="missing-leg")
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_order_leg_mismatch"):
        sm.ExecutionStateMachine.from_snapshot(replace(snapshot, orders=(broken_order,)))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_filled_sum_mismatch"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(snapshot, filled_quantity=snapshot.filled_quantity + Decimal("1"))
        )
    corrupt_identity = machine.snapshot()
    corrupt_identity.intent.intent_id = ""
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_intent_invalid"):
        sm.ExecutionStateMachine.from_snapshot(corrupt_identity)

    overflow_machine, _, _ = registered_machine()
    overflow_snapshot = overflow_machine.snapshot()
    huge_fill = replace(fill(), quantity=Decimal("8" * 32))
    overflow_snapshot = replace(
        overflow_snapshot,
        fills=(huge_fill, replace(huge_fill, gate_trade_id="trade-2")),
    )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_filled_quantity_invalid"):
        sm.ExecutionStateMachine.from_snapshot(overflow_snapshot)


def test_from_snapshot_rejects_corrupt_durable_identity_collections() -> None:
    machine, _, registered_order = registered_machine()
    base = machine.snapshot()

    with pytest.raises(sm.CorruptSnapshotError, match="execution_snapshot_required"):
        sm.ExecutionStateMachine.from_snapshot(cast(sm.ExecutionSnapshot, object()))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_authoritative_revision_invalid"):
        sm.ExecutionStateMachine.from_snapshot(replace(base, authoritative_revision=True))
    with pytest.raises(
        sm.CorruptSnapshotError,
        match="snapshot_authoritative_revision_inconsistent",
    ):
        sm.ExecutionStateMachine.from_snapshot(replace(base, authoritative_revision=1))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_paused_revision_invalid"):
        sm.ExecutionStateMachine.from_snapshot(replace(base, paused_authoritative_revision=1))
    paused = sm.ExecutionStateMachine(intent(IntentState.PAUSED)).snapshot()
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_paused_revision_invalid"):
        sm.ExecutionStateMachine.from_snapshot(replace(paused, paused_authoritative_revision=None))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_resume_approval_invalid"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(base, used_resume_approval_ids=cast(frozenset[str], {"approval"}))
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_clock_skew_event_invalid"):
        sm.ExecutionStateMachine.from_snapshot(replace(base, clock_skew_event_ids=frozenset({" "})))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_leg_invalid"):
        sm.ExecutionStateMachine.from_snapshot(replace(base, legs=(cast(OrderLeg, object()),)))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_duplicate_leg"):
        sm.ExecutionStateMachine.from_snapshot(replace(base, legs=(*base.legs, *base.legs)))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_leg_intent_mismatch"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(base, legs=(replace(base.legs[0], intent_id="other-intent"),))
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_order_invalid"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(base, orders=(cast(ExchangeOrder, object()),))
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_duplicate_order"):
        sm.ExecutionStateMachine.from_snapshot(replace(base, orders=(*base.orders, *base.orders)))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_order_intent_mismatch"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(base, orders=(replace(base.orders[0], intent_id="other-intent"),))
        )

    machine.apply_fill(fill())
    filled = machine.snapshot()
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_fill_invalid"):
        sm.ExecutionStateMachine.from_snapshot(replace(filled, fills=(cast(Fill, object()),)))
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_duplicate_fill"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(filled, fills=(*filled.fills, *filled.fills))
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_fill_ownership_mismatch"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(
                filled,
                fills=(replace(filled.fills[0], exchange_order_id="missing-order"),),
            )
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_leg_filled_sum_mismatch"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(
                filled,
                legs=(replace(filled.legs[0], filled_quantity=Decimal("2")),),
            )
        )

    update = sm.OrderUpdate(
        exchange_order_id="order-1",
        exchange_update_id="update-1",
        exchange_version=1,
        state=VenueOrderState.PARTIALLY_FILLED,
        cumulative_fill=Decimal("1.25"),
        occurred_at=T0 + timedelta(seconds=1),
    )
    machine.apply_order_update(registered_order, update)
    updated = machine.snapshot()
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_order_update_invalid"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(updated, order_updates=(cast(sm.OrderUpdate, object()),))
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_duplicate_order_update"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(updated, order_updates=(*updated.order_updates, *updated.order_updates))
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_order_update_version_invalid"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(
                updated,
                order_updates=(replace(updated.order_updates[0], exchange_version=2),),
            )
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_order_version_conflict"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(
                updated,
                order_updates=(replace(updated.order_updates[0], state=VenueOrderState.FILLED),),
            )
        )


def test_from_snapshot_rejects_corrupt_reconciliation_watermarks() -> None:
    machine = sm.ExecutionStateMachine(intent(IntentState.PAUSED))
    machine.record_authoritative_reconciliation(
        "reconciliation-1",
        occurred_at=T0 + timedelta(seconds=1),
    )
    snapshot = machine.snapshot()

    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_reconciliation_invalid"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(
                snapshot,
                reconciliations=(cast(sm.ReconciliationWatermark, object()),),
            )
        )
    with pytest.raises(sm.CorruptSnapshotError, match="snapshot_reconciliation_invalid"):
        sm.ExecutionStateMachine.from_snapshot(
            replace(
                snapshot,
                reconciliations=(*snapshot.reconciliations, *snapshot.reconciliations),
            )
        )


def test_execution_value_models_reject_wrong_states_and_nonfinite_numbers() -> None:
    with pytest.raises(ValueError, match="intent_state_required"):
        replace(intent(), state=cast(IntentState, ExchangeOrderState.FAILED))
    with pytest.raises(ValueError, match="intent_version_nonnegative"):
        replace(intent(), version=-1)
    with pytest.raises(ValueError, match="leg_quantity_nonnegative"):
        replace(leg(), requested_quantity=Decimal("-1"))
    with pytest.raises(ValueError, match="fill_quantity_positive"):
        replace(fill(), quantity=Decimal("0"))
    with pytest.raises(ValueError, match="venue_order_state_required"):
        sm.OrderUpdate(
            exchange_order_id="order-1",
            exchange_update_id="update-1",
            exchange_version=1,
            state=cast(VenueOrderState, ExchangeOrderState.WORKING),
            cumulative_fill=Decimal("0"),
            occurred_at=T0,
        )
    with pytest.raises(ValueError, match="exchange_version_nonnegative"):
        sm.OrderUpdate(
            exchange_order_id="order-1",
            exchange_update_id="update-1",
            exchange_version=-1,
            state=VenueOrderState.WORKING,
            cumulative_fill=Decimal("0"),
            occurred_at=T0,
        )
    with pytest.raises(ValueError, match="order_fill_nonnegative"):
        sm.OrderUpdate(
            exchange_order_id="order-1",
            exchange_update_id="update-1",
            exchange_version=1,
            state=VenueOrderState.WORKING,
            cumulative_fill=Decimal("NaN"),
            occurred_at=T0,
        )
    with pytest.raises(ValueError, match="resume_evidence_timestamp_order"):
        sm.ResumeEvidence(
            reconciliation_id="reconciliation-1",
            approval_id="approval-1",
            intent_id="intent-1",
            paused_intent_version=1,
            authoritative_revision=1,
            reconciled_at=T0 + timedelta(seconds=2),
            approved_at=T0 + timedelta(seconds=1),
            expires_at=T0 + timedelta(seconds=3),
        )


@pytest.mark.parametrize(
    "factory",
    [
        lambda: replace(intent(), intent_id=""),
        lambda: replace(leg(), leg_id=" "),
        lambda: replace(order(), exchange_order_id=""),
        lambda: replace(fill(), gate_trade_id=""),
        lambda: replace(
            sm.OrderUpdate(
                exchange_order_id="order-1",
                exchange_update_id="update-1",
                exchange_version=1,
                state=VenueOrderState.WORKING,
                cumulative_fill=Decimal("0"),
                occurred_at=T0,
            ),
            exchange_update_id="",
        ),
        lambda: replace(
            resume_evidence(sm.ExecutionStateMachine(intent(IntentState.PAUSED))),
            approval_id="",
        ),
    ],
)
def test_execution_models_reject_empty_identity_fields(factory: object) -> None:
    with pytest.raises(ValueError, match="nonempty_id_required"):
        factory()  # type: ignore[operator]


def test_clock_skewed_fill_is_preserved_and_moves_intent_to_safe_state() -> None:
    machine, _, _ = registered_machine(IntentState.WORKING)
    skewed = replace(fill(), received_at=T0)

    assert machine.apply_fill(skewed) is True
    assert machine.fill_count == 1
    assert machine.intent.state is IntentState.PAUSED
    assert machine.clock_skew_count == 1
