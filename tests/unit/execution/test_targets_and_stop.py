"""Fill-based target allocation, owned ledger, and stop protection tests."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, localcontext
from threading import Barrier

import pytest

from money_pipe.execution.accounting import OwnedLedger, allocate_targets
from money_pipe.execution.gate_result import GateCostKind
from money_pipe.domain.enums import VenueQuantityUnit
from money_pipe.execution.protection import (
    ConcurrentCloseError,
    ProtectionCoordinator,
    ProtectionError,
    ProtectionSnapshot,
)

D = Decimal


@pytest.mark.unit
def test_targets_use_actual_fill_and_final_target_absorbs_residue() -> None:
    assert allocate_targets(D("1.00"), 3, D("0.01")) == (
        D("0.33"),
        D("0.33"),
        D("0.34"),
    )
    assert allocate_targets(D("0.70"), 2, D("0.01")) == (D("0.35"), D("0.35"))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("filled", "count", "quantum"),
    [
        (D("0"), 2, D("0.01")),
        (D("1"), 0, D("0.01")),
        (D("1"), 2, D("0")),
        (D("0.01"), 2, D("0.01")),
    ],
)
def test_target_allocation_rejects_nonpositive_or_dust_inputs(
    filled: Decimal, count: int, quantum: Decimal
) -> None:
    with pytest.raises(ProtectionError):
        allocate_targets(filled, count, quantum)


@pytest.mark.unit
def test_owned_ledger_dedupes_fills_and_counts_only_base_fees_and_rebates() -> None:
    ledger = OwnedLedger("VVV")
    assert ledger.record_fill("trade-1", D("2"), fee=D("0.1"), fee_currency="VVV")
    assert not ledger.record_fill("trade-1", D("2"), fee=D("0.1"), fee_currency="VVV")
    assert ledger.record_fill(
        "trade-2", D("1"), fee=D("4"), fee_currency="USDT", rebate=D("0.05"), rebate_currency="VVV"
    )
    ledger.record_exit("exit-1", D("0.5"), authoritative_free_locked=D("3"))
    ledger.record_exit("exit-1", D("0.5"), authoritative_free_locked=D("3"))

    assert ledger.ledger_owned == D("2.45")
    assert ledger.exit_cap(D("2.2")) == D("2.2")
    assert ledger.exit_cap(D("9")) == D("2.45")


@pytest.mark.unit
def test_owned_ledger_rejects_conflicting_duplicate_identities() -> None:
    ledger = OwnedLedger("VVV")
    assert ledger.record_fill("trade-1", D("1"), fee=D("0.01"), fee_currency="VVV")
    assert not ledger.record_fill("trade-1", D("1"), fee=D("0.01"), fee_currency="vvv")

    with pytest.raises(ProtectionError, match="conflicting_fill_identity"):
        ledger.record_fill("trade-1", D("2"), fee=D("0.01"), fee_currency="VVV")

    assert ledger.record_exit("exit-1", D("0.2"), authoritative_free_locked=D("1"))
    assert not ledger.record_exit("exit-1", D("0.2"), authoritative_free_locked=D("1"))

    with pytest.raises(ProtectionError, match="conflicting_exit_identity"):
        ledger.record_exit("exit-1", D("0.3"), authoritative_free_locked=D("1"))


@pytest.mark.unit
def test_quote_gt_point_flows_do_not_change_owned_base() -> None:
    ledger = OwnedLedger("VVV")
    ledger.record_fill("trade-1", D("2"), fee=D("0.1"), fee_currency="VVV")

    assert ledger.record_cost(
        "fill:trade-1:quote-fee",
        kind=GateCostKind.FEE,
        amount=D("4"),
        currency="USDT",
    )
    assert ledger.record_cost(
        "fill:trade-1:gt-fee",
        kind=GateCostKind.FEE,
        amount=D("0.2"),
        currency="GT",
    )
    assert ledger.record_cost(
        "fill:trade-1:point-fee",
        kind=GateCostKind.FEE,
        amount=D("3"),
        currency="POINT",
    )

    assert ledger.ledger_owned == D("1.9")


@pytest.mark.unit
def test_order_rebate_replay_is_idempotent_and_conflict_fails_closed() -> None:
    ledger = OwnedLedger("VVV")
    ledger.record_fill("trade-1", D("1"))

    assert ledger.record_order_rebate("99887766", D("0.05"), "VVV")
    assert not ledger.record_order_rebate("99887766", D("0.05"), "vvv")
    assert ledger.ledger_owned == D("1.05")

    with pytest.raises(ProtectionError, match="conflicting_cost_identity"):
        ledger.record_order_rebate("99887766", D("0.06"), "VVV")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("operation", "error"),
    [
        (lambda: OwnedLedger(""), "base_asset_required"),
        (lambda: OwnedLedger("VVV").record_fill("", D("1")), "valid_fill_required"),
        (lambda: OwnedLedger("VVV").record_fill("f", D("NaN")), "valid_fill_required"),
        (
            lambda: OwnedLedger("VVV").record_fill("f", D("1"), fee=D("0.1"), fee_currency=None),
            "fee_currency_required",
        ),
        (
            lambda: OwnedLedger("VVV").record_fill(
                "f", D("1"), rebate=D("0.1"), rebate_currency=None
            ),
            "rebate_currency_required",
        ),
        (
            lambda: OwnedLedger("VVV").record_exit("", D("1"), authoritative_free_locked=D("1")),
            "valid_exit_required",
        ),
        (
            lambda: OwnedLedger("VVV").exit_cap(D("Infinity")),
            "valid_authoritative_balance_required",
        ),
    ],
)
def test_owned_ledger_rejects_ambiguous_or_invalid_inputs(
    operation: Callable[[], object], error: str
) -> None:
    with pytest.raises(ProtectionError, match=error):
        operation()


@pytest.mark.unit
def test_exit_record_cannot_exceed_ledger_or_authoritative_balance() -> None:
    ledger = OwnedLedger("VVV")
    ledger.record_fill("trade-1", D("1"))

    with pytest.raises(ProtectionError, match="exit_exceeds_owned_cap"):
        ledger.record_exit("exit-1", D("0.8"), authoritative_free_locked=D("0.7"))

    assert ledger.ledger_owned == D("1")


@pytest.mark.unit
def test_one_fenced_close_and_monotonic_sequence_handle_late_fill() -> None:
    protection = ProtectionCoordinator("intent-1")
    first_generation = protection.install(D("1.0"))
    second_generation = protection.install(D("1.2"))
    assert (first_generation, second_generation) == (1, 2)

    first = protection.next_exit(D("1.2"))
    assert (first.generation, first.sequence, first.quantity) == (2, 0, D("1.2"))
    with pytest.raises(ConcurrentCloseError, match="open_fenced_close"):
        protection.next_exit(D("1.2"))

    protection.complete(first, D("1.0"))
    second = protection.next_exit(D("0.2"))
    assert (second.generation, second.sequence, second.quantity) == (2, 1, D("0.2"))
    protection.complete(second, D("0.2"))

    protection.note_late_fill(D("0.1"))
    third = protection.next_exit(D("0.1"))
    assert (third.generation, third.sequence, third.quantity) == (2, 2, D("0.1"))
    protection.complete(third, D("0.1"))
    assert protection.residue_report() == D("0")


@pytest.mark.unit
def test_first_positive_owned_creates_generation_one_and_late_fill_resizes_same_generation() -> None:
    coordinator = ProtectionCoordinator("intent-1")

    first = coordinator.plan_owned_quantity(
        None,
        intent_id="intent-1",
        authoritative_owned=D("0.70"),
        target_count=2,
        quantity_quantum=D("0.01"),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
    )
    late = coordinator.plan_owned_quantity(
        ProtectionSnapshot(
            intent_id="intent-1",
            generation=first.generation,
            protected_quantity=first.desired_quantity,
            next_exit_sequence=0,
            active_stop_exchange_order_id="stop-order-1",
            pending_stop_exchange_order_id=None,
            latched_critical=False,
        ),
        intent_id="intent-1",
        authoritative_owned=D("1.00"),
        target_count=2,
        quantity_quantum=D("0.01"),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
    )

    assert first.generation == late.generation == 1
    assert late.target_quantities == (D("0.50"), D("0.50"))
    assert late.create_before_cancel


@pytest.mark.unit
def test_perpetual_replacement_uses_contract_quantity_and_reduce_only() -> None:
    coordinator = ProtectionCoordinator("intent-1")
    plan = coordinator.plan_owned_quantity(
        None,
        intent_id="intent-1",
        authoritative_owned=D("7"),
        target_count=2,
        quantity_quantum=D("1"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
    )

    assert plan.desired_quantity == D("7")
    assert plan.target_quantities == (D("3"), D("4"))
    assert plan.quantity_unit is VenueQuantityUnit.CONTRACT
    assert plan.reduce_only
    assert not plan.create_before_cancel


@pytest.mark.unit
def test_cancel_fill_race_stays_in_generation_and_retries_to_zero() -> None:
    protection = ProtectionCoordinator("intent-1")
    generation = protection.install(D("1"))
    first = protection.next_exit(D("1"))

    # The entry cancel races with an authoritative late fill while the first close is open.
    protection.note_late_fill(D("0.2"))
    protection.complete(first, D("1"))

    residual = protection.next_exit(D("0.2"))
    assert (residual.generation, residual.sequence, residual.quantity) == (
        generation,
        1,
        D("0.2"),
    )
    protection.complete(residual, D("0.2"))

    assert protection.residue_report() == D("0")


@pytest.mark.unit
def test_overfill_is_rejected_to_prevent_reverse_exposure() -> None:
    protection = ProtectionCoordinator("intent-1")
    protection.install(D("1"))
    attempt = protection.next_exit(D("1"))

    with pytest.raises(ProtectionError, match="exit_fill_exceeds_request"):
        protection.complete(attempt, D("1.01"))


@pytest.mark.unit
def test_venue_timeout_latches_critical_and_repeats_residue_report() -> None:
    protection = ProtectionCoordinator("intent-1")
    protection.install(D("1"))
    attempt = protection.next_exit(D("1"))

    protection.venue_unavailable(attempt, D("0.4"))

    assert protection.latched_critical
    assert protection.residue_report() == D("0.4")
    assert protection.residue_report() == D("0.4")
    protection.reconcile_after_recovery(attempt, D("0.4"))

    with pytest.raises(ProtectionError, match="critical_latch_active"):
        protection.install(D("0.4"))

    retry = protection.next_exit(D("0.4"))
    assert retry.sequence == 1
    assert protection.latched_critical


@pytest.mark.unit
def test_protection_rejects_stale_attempts_and_invalid_lifecycle_inputs() -> None:
    with pytest.raises(ProtectionError, match="intent_id_required"):
        ProtectionCoordinator("")

    protection = ProtectionCoordinator("intent-1")
    with pytest.raises(ProtectionError, match="protection_generation_required"):
        protection.next_exit(D("1"))
    with pytest.raises(ProtectionError, match="protection_generation_required"):
        protection.note_late_fill(D("1"))
    with pytest.raises(ProtectionError, match="positive_protected_quantity_required"):
        protection.install(D("0"))

    protection.install(D("1"))
    attempt = protection.next_exit(D("0.8"))
    assert attempt.quantity == D("0.8")
    with pytest.raises(ConcurrentCloseError, match="open_fenced_close"):
        protection.install(D("1"))
    stale = type(attempt)("intent-1", attempt.generation, attempt.sequence + 1, D("0.8"))
    with pytest.raises(ProtectionError, match="current_exit_attempt_required"):
        protection.complete(stale, D("0"))
    with pytest.raises(ProtectionError, match="nonnegative_exit_fill_required"):
        protection.complete(attempt, D("-0.1"))
    with pytest.raises(ProtectionError, match="positive_residue_required"):
        protection.venue_unavailable(attempt, D("0"))
    with pytest.raises(ProtectionError, match="nonnegative_owned_quantity_required"):
        protection.reconcile_after_recovery(attempt, D("-0.1"))


@pytest.mark.unit
def test_concurrent_exit_open_allows_exactly_one_fenced_close() -> None:
    protection = ProtectionCoordinator("intent-1")
    protection.install(D("1"))
    barrier = Barrier(3)

    def open_exit() -> str:
        barrier.wait()
        try:
            protection.next_exit(D("1"))
        except ConcurrentCloseError:
            return "rejected"
        return "opened"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(open_exit) for _ in range(2)]
        barrier.wait()
        outcomes = sorted(future.result() for future in futures)

    assert outcomes == ["opened", "rejected"]


@pytest.mark.unit
def test_quantity_accounting_is_independent_of_caller_decimal_context() -> None:
    ledger = OwnedLedger("VVV")
    protection = ProtectionCoordinator("intent-1")
    protection.install(D("1e30"))
    ledger.record_fill("large", D("1e30"))

    with localcontext() as context:
        context.prec = 4
        ledger.record_fill("small", D("1"))
        protection.note_late_fill(D("1"))
        targets = allocate_targets(D("1.00"), 3, D("0.01"))

    assert ledger.ledger_owned == D("1000000000000000000000000000001")
    attempt = protection.next_exit(D("1000000000000000000000000000001"))
    assert attempt.quantity == D("1000000000000000000000000000001")
    assert targets == (D("0.33"), D("0.33"), D("0.34"))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("filled", "count", "quantum"),
    [
        (D("1e10000000"), 2, D("0.01")),
        (D("1." + "1" * 33), 2, D("0.01")),
        (D("1"), "2", D("0.01")),
    ],
)
def test_target_allocation_normalizes_decimal_and_runtime_type_failures(
    filled: Decimal,
    count: object,
    quantum: Decimal,
) -> None:
    with pytest.raises(ProtectionError, match="valid_target_allocation_required"):
        allocate_targets(filled, count, quantum)  # type: ignore[arg-type]


@pytest.mark.unit
def test_runtime_identity_types_are_rejected_fail_closed() -> None:
    with pytest.raises(ProtectionError, match="intent_id_required"):
        ProtectionCoordinator(1)  # type: ignore[arg-type]

    ledger = OwnedLedger("VVV")
    with pytest.raises(ProtectionError, match="valid_fill_required"):
        ledger.record_fill(1, D("1"))  # type: ignore[arg-type]
    ledger.record_fill("fill-1", D("1"))
    with pytest.raises(ProtectionError, match="valid_exit_required"):
        ledger.record_exit(1, D("0.1"), authoritative_free_locked=D("1"))  # type: ignore[arg-type]
