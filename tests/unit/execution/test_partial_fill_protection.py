"""첫 부분체결부터 무보호 구간 없이 보호 계획을 만드는 계약 테스트.

---

AI-Structured English:
- First positive authoritative ownership creates protection generation one.
- A resize creates the replacement before the active stop can be cancelled.
- Contract protection remains reduce-only and uses contract units.
"""

from decimal import Decimal

import pytest

from money_pipe.domain.enums import VenueQuantityUnit
from money_pipe.execution.protection import (
    ProtectionCoordinator,
    ProtectionError,
    ProtectionSnapshot,
)

pytestmark = pytest.mark.unit


def test_replacement_plan_never_cancels_old_protection_first() -> None:
    coordinator = ProtectionCoordinator("intent-1")
    current = ProtectionSnapshot(
        intent_id="intent-1",
        generation=1,
        protected_quantity=Decimal("1"),
        next_exit_sequence=0,
        active_stop_exchange_order_id="old-working-stop",
        pending_stop_exchange_order_id=None,
        latched_critical=False,
    )

    plan = coordinator.plan_owned_quantity(
        current,
        intent_id="intent-1",
        authoritative_owned=Decimal("1.2"),
        target_count=3,
        quantity_quantum=Decimal("0.1"),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
    )

    assert plan.generation == 1
    assert plan.create_before_cancel
    assert plan.target_quantities == (
        Decimal("0.4"),
        Decimal("0.4"),
        Decimal("0.4"),
    )


def test_pending_stop_must_be_reconciled_before_another_replacement() -> None:
    coordinator = ProtectionCoordinator("intent-1")
    current = ProtectionSnapshot(
        intent_id="intent-1",
        generation=1,
        protected_quantity=Decimal("1"),
        next_exit_sequence=0,
        active_stop_exchange_order_id="old-working-stop",
        pending_stop_exchange_order_id="replacement-awaiting-authority",
        latched_critical=False,
    )

    with pytest.raises(ProtectionError, match="pending_stop_reconciliation_required"):
        coordinator.plan_owned_quantity(
            current,
            intent_id="intent-1",
            authoritative_owned=Decimal("1.2"),
            target_count=2,
            quantity_quantum=Decimal("0.1"),
            quantity_unit=VenueQuantityUnit.BASE_ASSET,
        )


def test_target_count_shrinks_to_available_quantity_units() -> None:
    coordinator = ProtectionCoordinator("intent-1")

    plan = coordinator.plan_owned_quantity(
        None,
        intent_id="intent-1",
        authoritative_owned=Decimal("2"),
        target_count=3,
        quantity_quantum=Decimal("1"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
    )

    assert plan.target_quantities == (Decimal("1"), Decimal("1"))
