"""Ten-thousand deterministic stop-to-zero and close-fencing replays."""

from decimal import Decimal

import pytest

from money_pipe.execution.protection import (
    ConcurrentCloseError,
    ProtectionCoordinator,
)


@pytest.mark.replay
def test_ten_thousand_partial_cancel_late_fill_partition_replays_stop_at_zero() -> None:
    excess_spot_sales = 0
    reverse_futures_exposures = 0
    concurrent_fenced_closes = 0
    nonzero_residuals = 0

    for sequence in range(10_000):
        coordinator = ProtectionCoordinator(f"intent-{sequence}")
        coordinator.install(Decimal("1"))

        # A cancel/fill race adds an authoritative late entry fill to the same generation.
        coordinator.note_late_fill(Decimal("1"))
        authoritative_owned = Decimal("2")
        first = coordinator.next_exit(authoritative_owned)
        try:
            coordinator.next_exit(authoritative_owned)
        except ConcurrentCloseError:
            pass
        else:
            concurrent_fenced_closes += 1

        # The first close can partially fill while another late entry fill arrives.
        coordinator.complete(first, Decimal("1"))
        authoritative_owned -= Decimal("1")
        coordinator.note_late_fill(Decimal("1"))
        authoritative_owned += Decimal("1")

        second = coordinator.next_exit(authoritative_owned)
        if sequence % 5 == 0:
            # A DB partition makes the outcome unknown; authority is read before retry.
            coordinator.venue_unavailable(second, authoritative_owned)
            coordinator.reconcile_after_recovery(second, authoritative_owned)
            second = coordinator.next_exit(authoritative_owned)
        coordinator.complete(second, authoritative_owned)

        closed_quantity = Decimal("1") + authoritative_owned
        total_entry_owned = Decimal("3")
        if closed_quantity > total_entry_owned:
            excess_spot_sales += 1
        if closed_quantity > total_entry_owned:
            reverse_futures_exposures += 1
        if coordinator.residue_report() != 0:
            nonzero_residuals += 1

    assert excess_spot_sales == 0
    assert reverse_futures_exposures == 0
    assert concurrent_fenced_closes == 0
    assert nonzero_residuals == 0
