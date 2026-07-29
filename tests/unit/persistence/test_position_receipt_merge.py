"""Fake-session tests for authoritative perpetual TARGET drain completion."""

from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from tests.unit.persistence.test_durable_manual_uow import (
    FakeSession,
    FakeSessionFactory,
)
from tests.unit.persistence.test_protection_target_persistence import (
    _complete_reconciliation,
    _installed_perpetual_target,
    _owned,
)

from money_pipe.config import Environment
from money_pipe.domain.enums import (
    MarketType,
    OrderLegType,
    PositionDirection,
    VenueQuantityUnit,
)
from money_pipe.execution.gate_result import VenueOrderState
from money_pipe.execution.outbox import OutboxKind, OutboxState
from money_pipe.execution.protection import ProtectionPlan
from money_pipe.exchange.gate.position_receipt import (
    GatePositionReceiptIssuer,
    GatePositionReceiptVerifier,
    create_gate_position_receipt_authority_pair,
)
from money_pipe.persistence import repository as persistence
from money_pipe.persistence.models import (
    ExchangeOrderRow,
    ExchangeOrderUpdateRow,
    GatePositionReceiptApplicationRow,
    OrderLegRow,
    OutboxMessageRow,
)
from money_pipe.persistence.repository import (
    PersistenceContractError,
    SqlAlchemyOutboxRepository,
    _persist_protection_order_plan,
)


class PositionReceiptFakeSession(FakeSession):
    """Add durable receipt-state lookup to the existing row-aware fake."""

    async def get(
        self,
        model: type[object],
        key: str,
        *,
        with_for_update: bool = False,
    ) -> object | None:
        if model is GatePositionReceiptApplicationRow:
            self.get_calls.append((model, key, with_for_update))
            return self._added_by_key(model, "intent_id", key)
        return await super().get(model, key, with_for_update=with_for_update)


def _upgrade_session(session: FakeSession) -> PositionReceiptFakeSession:
    session.__class__ = PositionReceiptFakeSession
    return cast(PositionReceiptFakeSession, session)


async def _drained_position(
    *,
    residue: Decimal = Decimal("3"),
    venue_quantity: Decimal | None = None,
    owned_quantity: Decimal | None = None,
    include_owned_ledger: bool = True,
    source_sequence: int = 10,
    authoritative_stop: bool = True,
    observed_offset_seconds: int = 1,
    stop_observed_offset_seconds: int = 2,
):
    venue_quantity = residue if venue_quantity is None else venue_quantity
    owned_quantity = residue if owned_quantity is None else owned_quantity
    safe_target_quantity = min(venue_quantity, owned_quantity)
    (
        envelope,
        raw_session,
        intent,
        protection,
        target_leg,
        target_order,
        _,
    ) = await _installed_perpetual_target(quantity=Decimal("3"))
    session = _upgrade_session(raw_session)
    drained_at = envelope.preview.created_at + timedelta(seconds=1)
    await persistence._begin_target_drain(
        cast(Any, session),
        intent=intent,
        protection=protection,
        now=drained_at,
    )
    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
        and row.exchange_order_id == target_order.exchange_order_id
    )
    cancel.state = OutboxState.ACKED.value
    cancel.acked_at = drained_at
    target_leg.state = VenueOrderState.CANCELLED.value
    target_order.state = VenueOrderState.CANCELLED.value
    target_order.cumulative_venue_fill = Decimal("3") - owned_quantity
    target_order.terminal_at = drained_at
    target_order.last_reconciled_at = drained_at
    session.add(_complete_reconciliation(target_order, now=drained_at))

    if safe_target_quantity > 0:
        if safe_target_quantity == Decimal("3"):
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
        else:
            plan = ProtectionPlan(
                generation=protection.generation,
                desired_quantity=safe_target_quantity,
                target_quantities=(safe_target_quantity,),
                quantity_unit=VenueQuantityUnit.CONTRACT,
                reduce_only=True,
                create_before_cancel=True,
            )
            stop_order_id = await _persist_protection_order_plan(
                cast(Any, session),
                intent=intent,
                envelope=envelope,
                plan=plan,
                now=drained_at,
            )
            stop_order = next(
                row
                for row in session.added
                if isinstance(row, ExchangeOrderRow)
                and row.exchange_order_id == stop_order_id
            )
            stop_leg = next(
                row
                for row in session.added
                if isinstance(row, OrderLegRow) and row.leg_id == stop_order.leg_id
            )
        stop_outbox = next(
            row
            for row in session.added
            if isinstance(row, OutboxMessageRow)
            and row.kind == OutboxKind.GATE_ORDER.value
            and row.exchange_order_id == stop_order.exchange_order_id
        )
        stop_leg.state = VenueOrderState.WORKING.value
        stop_order.state = VenueOrderState.WORKING.value
        stop_order.gate_order_id = "gate-stop-authoritative"
        stop_order.version = 1
        stop_order.cumulative_venue_fill = Decimal(0)
        stop_observed_at = drained_at + timedelta(
            seconds=stop_observed_offset_seconds
        )
        stop_order.last_reconciled_at = stop_observed_at
        stop_outbox.state = OutboxState.ACKED.value
        protection.protected_quantity = safe_target_quantity
        protection.quantity_unit = VenueQuantityUnit.CONTRACT.value
        protection.active_stop_exchange_order_id = stop_order.exchange_order_id
        protection.pending_stop_exchange_order_id = None
        protection.state = "ACTIVE"
        session.add(
            ExchangeOrderUpdateRow(
                order_update_id=f"018f1e2d-3c4b-7a69-c100-{source_sequence:012d}",
                exchange_order_id=stop_order.exchange_order_id,
                exchange_update_id="sha256:" + "c" * 64,
                exchange_version=1,
                venue_state=VenueOrderState.WORKING.value,
                cumulative_venue_fill=Decimal(0),
                evidence_source=(
                    persistence.OrderEvidenceSource.AUTHORITATIVE_READ.value
                    if authoritative_stop
                    else persistence.OrderEvidenceSource.POST_RESPONSE.value
                ),
                result_hash="sha256:" + "c" * 64,
                event_at=stop_observed_at,
            )
        )

    if include_owned_ledger:
        session.add(
            _owned(
                intent_id=intent.intent_id,
                source_kind="FILL",
                source_id=f"owned-entry-{source_sequence}",
                quantity=Decimal("3"),
                now=drained_at,
            )
        )
        exited = Decimal("3") - owned_quantity
        if exited > 0:
            session.add(
                _owned(
                    intent_id=intent.intent_id,
                    source_kind="EXIT",
                    source_id=f"owned-exit-{source_sequence}",
                    quantity=-exited,
                    now=drained_at,
                )
            )

    authority = create_gate_position_receipt_authority_pair()
    receipt = authority.issuer.issue(
        environment=Environment.TESTNET,
        hashed_account=intent.hashed_account,
        market_type=MarketType.PERPETUAL,
        symbol=intent.symbol,
        side=PositionDirection(intent.direction),
        venue_position_quantity=venue_quantity,
        quantity_unit=VenueQuantityUnit.CONTRACT,
        observed_at=drained_at + timedelta(seconds=observed_offset_seconds),
        source_hash="sha256:" + "d" * 64,
        source_sequence=source_sequence,
    )
    repository = SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    )
    return (
        envelope,
        session,
        intent,
        protection,
        authority,
        receipt,
        repository,
    )


async def test_positive_residue_rebuilds_exactly_one_next_target_revision() -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(residue=Decimal("2"))

    result = await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=envelope.preview.created_at + timedelta(seconds=3),
    )

    revision_two = [
        row
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.TARGET.value
        and row.target_revision == 2
    ]
    assert result.applied is True
    assert result.duplicate is False
    assert result.rebuilt is True
    assert result.target_revision == 2
    assert [row.requested_quantity for row in revision_two] == [Decimal("2")]
    assert protection.target_revision == 2
    assert protection.target_state == "CREATING"
    assert protection.target_sized_quantity == Decimal("2")
    applied = next(
        row
        for row in session.added
        if isinstance(row, GatePositionReceiptApplicationRow)
    )
    assert applied.intent_id == protection.intent_id
    assert applied.source_sequence == 10
    assert applied.source_hash == receipt.source_hash
    assert applied.receipt_hash == receipt.receipt_hash
    assert applied.applied_target_revision == 2


@pytest.mark.parametrize(
    ("venue_quantity", "owned_quantity", "expected"),
    (
        (Decimal("5"), Decimal("2"), Decimal("2")),
        (Decimal("1"), Decimal("2"), Decimal("1")),
    ),
)
async def test_target_quantity_is_capped_by_venue_and_intent_owned_proofs(
    venue_quantity: Decimal,
    owned_quantity: Decimal,
    expected: Decimal,
) -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(
        residue=owned_quantity,
        venue_quantity=venue_quantity,
        owned_quantity=owned_quantity,
    )

    result = await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=envelope.preview.created_at + timedelta(seconds=3),
    )

    revision_two = [
        row.requested_quantity
        for row in session.added
        if isinstance(row, OrderLegRow)
        and row.leg_type == OrderLegType.TARGET.value
        and row.target_revision == 2
    ]
    assert result.applied is True
    assert revision_two == [expected]
    assert protection.target_sized_quantity == expected
    assert sum(revision_two, Decimal(0)) <= venue_quantity
    assert sum(revision_two, Decimal(0)) <= owned_quantity


async def test_positive_venue_position_without_owned_ledger_stays_draining() -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(
        residue=Decimal("2"),
        include_owned_ledger=False,
    )

    result = await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=envelope.preview.created_at + timedelta(seconds=3),
    )

    assert result.applied is False
    assert protection.target_state == "DRAINING"
    assert not any(
        isinstance(row, GatePositionReceiptApplicationRow)
        for row in session.added
    )
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_exact_duplicate_is_idempotent_after_repository_restart() -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(residue=Decimal("2"))
    now = envelope.preview.created_at + timedelta(seconds=3)
    await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=now,
    )
    before = len(
        [
            row
            for row in session.added
            if isinstance(row, OrderLegRow) and row.target_revision == 2
        ]
    )

    restarted = SqlAlchemyOutboxRepository(
        cast(Any, FakeSessionFactory(session))
    )
    duplicate = await restarted.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=now + timedelta(seconds=1),
    )

    after = len(
        [
            row
            for row in session.added
            if isinstance(row, OrderLegRow) and row.target_revision == 2
        ]
    )
    assert duplicate.applied is False
    assert duplicate.duplicate is True
    assert duplicate.rebuilt is True
    assert duplicate.target_revision == 2
    assert after == before == 1


async def test_zero_position_closes_drain_without_requiring_or_rebuilding_stop() -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(residue=Decimal(0))

    result = await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=envelope.preview.created_at + timedelta(seconds=3),
    )

    assert result.applied is True
    assert result.duplicate is False
    assert result.rebuilt is False
    assert result.target_revision == 1
    assert protection.target_revision == 1
    assert protection.target_state == "CLOSED"
    assert protection.target_sized_quantity == 0
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_non_authoritative_stop_keeps_positive_position_draining() -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(
        residue=Decimal("2"),
        authoritative_stop=False,
    )

    result = await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=envelope.preview.created_at + timedelta(seconds=3),
    )

    assert result.applied is False
    assert result.duplicate is False
    assert result.rebuilt is False
    assert result.target_revision == 1
    assert protection.target_state == "DRAINING"
    assert not any(
        isinstance(row, GatePositionReceiptApplicationRow)
        for row in session.added
    )
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_stop_read_before_position_receipt_keeps_target_draining() -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(
        residue=Decimal("2"),
        stop_observed_offset_seconds=0,
    )

    result = await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=envelope.preview.created_at + timedelta(seconds=3),
    )

    assert result.applied is False
    assert protection.target_state == "DRAINING"
    assert not any(
        isinstance(row, GatePositionReceiptApplicationRow)
        for row in session.added
    )
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


async def test_incomplete_old_target_cancel_keeps_receipt_unapplied() -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(residue=Decimal("2"))
    cancel = next(
        row
        for row in session.added
        if isinstance(row, OutboxMessageRow)
        and row.kind == OutboxKind.GATE_CANCEL.value
    )
    cancel.state = OutboxState.UNKNOWN_IN_FLIGHT.value

    result = await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=envelope.preview.created_at + timedelta(seconds=3),
    )

    assert result.applied is False
    assert protection.target_state == "DRAINING"
    assert not any(
        isinstance(row, GatePositionReceiptApplicationRow)
        for row in session.added
    )


@pytest.mark.parametrize(
    "observed_offset_seconds",
    (-1, 3),
)
async def test_pre_drain_or_future_receipt_cannot_rebuild_target(
    observed_offset_seconds: int,
) -> None:
    (
        envelope,
        session,
        _,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(
        residue=Decimal("2"),
        observed_offset_seconds=observed_offset_seconds,
    )

    result = await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=envelope.preview.created_at + timedelta(seconds=3),
    )

    assert result.applied is False
    assert protection.target_state == "DRAINING"
    assert not any(
        isinstance(row, GatePositionReceiptApplicationRow)
        for row in session.added
    )
    assert not any(
        isinstance(row, OrderLegRow) and row.target_revision == 2
        for row in session.added
    )


@pytest.mark.parametrize(
    "mismatch",
    ("account", "symbol", "side"),
)
async def test_wrong_receipt_binding_is_rejected(mismatch: str) -> None:
    (
        envelope,
        session,
        intent,
        protection,
        authority,
        _,
        repository,
    ) = await _drained_position(residue=Decimal("2"))
    fields: dict[str, object] = {
        "environment": Environment.TESTNET,
        "hashed_account": intent.hashed_account,
        "market_type": MarketType.PERPETUAL,
        "symbol": intent.symbol,
        "side": PositionDirection(intent.direction),
        "venue_position_quantity": Decimal("2"),
        "quantity_unit": VenueQuantityUnit.CONTRACT,
        "observed_at": envelope.preview.created_at + timedelta(seconds=2),
        "source_hash": "sha256:" + "e" * 64,
        "source_sequence": 11,
    }
    if mismatch == "account":
        fields["hashed_account"] = "sha256:" + "f" * 64
    elif mismatch == "symbol":
        fields["symbol"] = "OTHER_USDT"
    else:
        fields["side"] = PositionDirection.SHORT
    receipt = authority.issuer.issue(**fields)  # type: ignore[arg-type]

    with pytest.raises(
        PersistenceContractError,
        match=f"position_receipt_{mismatch}_mismatch",
    ):
        await repository.merge_authoritative_position_receipt(
            intent_id=protection.intent_id,
            receipt=receipt,
            verifier=authority.verifier,
            now=envelope.preview.created_at + timedelta(seconds=3),
        )

    assert not any(
        isinstance(row, GatePositionReceiptApplicationRow)
        for row in session.added
    )


async def test_stale_or_conflicting_sequence_is_rejected_after_apply() -> None:
    (
        envelope,
        _,
        intent,
        protection,
        authority,
        receipt,
        repository,
    ) = await _drained_position(residue=Decimal("2"), source_sequence=10)
    now = envelope.preview.created_at + timedelta(seconds=3)
    await repository.merge_authoritative_position_receipt(
        intent_id=protection.intent_id,
        receipt=receipt,
        verifier=authority.verifier,
        now=now,
    )

    for sequence in (9, 10):
        stale = authority.issuer.issue(
            environment=Environment.TESTNET,
            hashed_account=intent.hashed_account,
            market_type=MarketType.PERPETUAL,
            symbol=intent.symbol,
            side=PositionDirection(intent.direction),
            venue_position_quantity=Decimal("2"),
            quantity_unit=VenueQuantityUnit.CONTRACT,
            observed_at=receipt.observed_at,
            source_hash="sha256:" + "f" * 64,
            source_sequence=sequence,
        )
        code = (
            "position_receipt_stale_sequence"
            if sequence == 9
            else "position_receipt_sequence_conflict"
        )
        with pytest.raises(PersistenceContractError, match=code):
            await repository.merge_authoritative_position_receipt(
                intent_id=protection.intent_id,
                receipt=stale,
                verifier=authority.verifier,
                now=now + timedelta(seconds=1),
            )
