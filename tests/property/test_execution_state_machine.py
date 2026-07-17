"""Properties for the closed execution graph and deterministic replay."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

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
)

T0 = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)

PRIMARY_INTENT_TRANSITIONS: dict[IntentState, set[IntentState]] = {
    IntentState.RECEIVED: {IntentState.PARSED},
    IntentState.PARSED: {IntentState.VALIDATED},
    IntentState.VALIDATED: {IntentState.PREVIEWED},
    IntentState.PREVIEWED: {IntentState.CONFIRMED},
    IntentState.CONFIRMED: {IntentState.PERSISTED},
    IntentState.PERSISTED: {IntentState.SUBMITTING},
    IntentState.SUBMITTING: {IntentState.WORKING},
    IntentState.WORKING: {
        IntentState.PARTIALLY_FILLED,
        IntentState.CANCELLING,
        IntentState.EXITING,
    },
    IntentState.PARTIALLY_FILLED: {
        IntentState.COMPLETED,
        IntentState.CANCELLING,
        IntentState.EXITING,
    },
    IntentState.CANCELLING: {IntentState.CANCELLED},
    IntentState.COMPLETED: {IntentState.EXITING},
    IntentState.EXITING: {IntentState.COMPLETED},
}
SAFETY_TRANSITIONS = {
    IntentState.PAUSED,
    IntentState.FAILED,
    IntentState.LATCHED_CRITICAL,
}
TERMINAL_INTENT_STATES = {
    IntentState.CANCELLED,
    IntentState.FAILED,
    IntentState.LATCHED_CRITICAL,
}
EXPECTED_INTENT_TRANSITIONS: dict[IntentState, set[IntentState]] = {
    state: (
        set()
        if state in TERMINAL_INTENT_STATES
        else {
            IntentState.VALIDATED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
        if state is IntentState.PAUSED
        else PRIMARY_INTENT_TRANSITIONS[state] | SAFETY_TRANSITIONS
    )
    for state in IntentState
}


def new_machine(state: IntentState = IntentState.PERSISTED) -> sm.ExecutionStateMachine:
    return sm.ExecutionStateMachine(
        OrderIntent(
            intent_id="intent-1",
            correlation_id="correlation-1",
            state=state,
            version=0,
            updated_at=T0,
        )
    )


def register_execution(machine: sm.ExecutionStateMachine) -> None:
    machine.register_leg(
        OrderLeg(
            leg_id="leg-1",
            intent_id="intent-1",
            state=OrderLegState.WORKING,
            requested_quantity=Decimal("100"),
            filled_quantity=Decimal("0"),
            updated_at=T0,
        )
    )
    machine.register_order(
        ExchangeOrder(
            exchange_order_id="order-1",
            intent_id="intent-1",
            leg_id="leg-1",
            state=ExchangeOrderState.WORKING,
            version=0,
            cumulative_fill=Decimal("0"),
            updated_at=T0,
        )
    )


def fill(trade_number: int) -> Fill:
    timestamp = T0 + timedelta(seconds=trade_number + 1)
    return Fill(
        environment="TESTNET",
        hashed_account="sha256:account",
        gate_trade_id=f"trade-{trade_number}",
        exchange_order_id="order-1",
        intent_id="intent-1",
        leg_id="leg-1",
        state=FillState.RECORDED,
        quantity=Decimal("0.25"),
        price=Decimal("100.50"),
        occurred_at=timestamp,
        received_at=timestamp,
    )


@pytest.mark.parametrize("current", list(IntentState))
@pytest.mark.parametrize("target", list(IntentState))
def test_every_intent_state_pair_matches_the_approved_graph(
    current: IntentState,
    target: IntentState,
) -> None:
    machine = new_machine(current)

    if target in EXPECTED_INTENT_TRANSITIONS[current]:
        if current is IntentState.PAUSED and target is IntentState.VALIDATED:
            authoritative_revision = machine.record_authoritative_reconciliation(
                "reconciliation-1",
                occurred_at=T0 + timedelta(seconds=1),
            )
            evidence = sm.ResumeEvidence(
                reconciliation_id="reconciliation-1",
                approval_id="approval-1",
                intent_id="intent-1",
                paused_intent_version=0,
                authoritative_revision=authoritative_revision,
                reconciled_at=T0 + timedelta(seconds=1),
                approved_at=T0 + timedelta(seconds=2),
                expires_at=T0 + timedelta(seconds=4),
            )
            machine.transition_intent(
                target,
                occurred_at=T0 + timedelta(seconds=3),
                resume_evidence=evidence,
            )
        else:
            machine.transition_intent(target, occurred_at=T0 + timedelta(seconds=1))
        assert machine.intent.state is target
    else:
        with pytest.raises(sm.InvalidStateTransition, match="invalid_intent_transition"):
            machine.transition_intent(target, occurred_at=T0 + timedelta(seconds=1))
        assert machine.intent.state is current


@given(st.lists(st.integers(min_value=0, max_value=20), min_size=1, max_size=80))
def test_duplicate_fill_replay_is_idempotent_across_restart(trade_numbers: list[int]) -> None:
    uninterrupted = new_machine()
    register_execution(uninterrupted)
    for trade_number in trade_numbers:
        uninterrupted.apply_fill(fill(trade_number))

    restarted = new_machine()
    register_execution(restarted)
    midpoint = len(trade_numbers) // 2
    for trade_number in trade_numbers[:midpoint]:
        restarted.apply_fill(fill(trade_number))
    restarted = sm.ExecutionStateMachine.from_snapshot(restarted.snapshot())
    for trade_number in trade_numbers[midpoint:]:
        restarted.apply_fill(fill(trade_number))

    assert restarted.snapshot() == uninterrupted.snapshot()
    assert restarted.fill_count == len(set(trade_numbers))
    assert restarted.filled_quantity == Decimal("0.25") * len(set(trade_numbers))
