"""수동 주문의 ACK 이후 부분체결·완전체결 재조정 여정을 검증한다.

---

AI-Structured English:
- A confirmed manual order is posted once and remains read-only during reconciliation.
- Authoritative fills must produce owned quantity and protection generation one.
- Terminal reporting and causal audit evidence are assembled from persisted facts.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from money_pipe.domain.enums import OrderSide, VenueQuantityUnit
from money_pipe.execution.accounting import OwnedLedger
from money_pipe.execution.dispatcher import DispatchOutcome
from money_pipe.execution.gate_result import (
    GateAuthoritativeOrderSnapshot,
    GateOrderDisposition,
    GateOrderReadResult,
    GateOrderResult,
    GateSubmissionOutcome,
    NormalizedGateFill,
    VenueOrderState,
)
from money_pipe.execution.protection import (
    ProtectionCoordinator,
    ProtectionPlan,
    ProtectionSnapshot,
)
from money_pipe.execution.reconciliation import (
    InMemoryOrderReconciliationRepository,
    OrderReconciler,
    ReconciliationClaim,
    ReconciliationContext,
    ReconciliationMergeResult,
)
from money_pipe.reporting.preview import ReportContext, RiskLimitStatus
from money_pipe.reporting.trade import (
    OrderReportStatus,
    ReportHealth,
    render_trade_report,
    trade_report_from_gate_result,
)
from tests.integration.test_manual_signal_journey import (
    AUTHORIZED_CHAT_REF,
    AUTHORIZED_PRINCIPAL_REF,
    HASHED_ACCOUNT,
    NOW,
    _confirm,
    _harness,
    _prepare,
)

pytestmark = pytest.mark.integration


class SnapshotReader:
    def __init__(self, results: tuple[GateOrderReadResult, ...]) -> None:
        self._results = iter(results)
        self.post_calls = 0

    async def read_order(
        self,
        context: ReconciliationContext,
    ) -> GateOrderReadResult:
        del context
        return next(self._results)


class ProtectedReconciliationRepository:
    """Join authoritative fills to owned accounting, protection, and audit."""

    def __init__(
        self,
        delegate: InMemoryOrderReconciliationRepository,
        *,
        intent_id: str,
        base_asset: str,
        target_count: int,
        quantity_quantum: Decimal,
        quantity_unit: VenueQuantityUnit,
        audit_path: list[str],
    ) -> None:
        self._delegate = delegate
        self._ledger = OwnedLedger(base_asset)
        self._coordinator = ProtectionCoordinator(intent_id)
        self._intent_id = intent_id
        self._target_count = target_count
        self._quantity_quantum = quantity_quantum
        self._quantity_unit = quantity_unit
        self._merged_snapshot_hashes: set[str] = set()
        self.audit_path = audit_path
        self.protection: ProtectionSnapshot | None = None
        self.plans: list[ProtectionPlan] = []

    async def schedule(
        self,
        exchange_order_id: str,
        *,
        next_poll_at,
    ) -> None:
        await self._delegate.schedule(
            exchange_order_id,
            next_poll_at=next_poll_at,
        )

    async def claim_next(
        self,
        owner: str,
        *,
        now,
        lease,
    ) -> ReconciliationClaim | None:
        return await self._delegate.claim_next(
            owner,
            now=now,
            lease=lease,
        )

    async def load_context(
        self,
        claim: ReconciliationClaim,
    ) -> ReconciliationContext:
        return await self._delegate.load_context(claim)

    async def merge_snapshot(
        self,
        claim: ReconciliationClaim,
        snapshot: GateAuthoritativeOrderSnapshot,
        *,
        now,
        poll_after,
        fill_stability_window,
    ) -> ReconciliationMergeResult:
        merged = await self._delegate.merge_snapshot(
            claim,
            snapshot,
            now=now,
            poll_after=poll_after,
            fill_stability_window=fill_stability_window,
        )
        if snapshot.snapshot_hash in self._merged_snapshot_hashes:
            return replace(
                merged,
                authoritative_owned_quantity=self._ledger.ledger_owned,
                protection_generation=(
                    None if self.protection is None else self.protection.generation
                ),
            )
        self._merged_snapshot_hashes.add(snapshot.snapshot_hash)
        self.audit_path.append("gate.result.reconciled")
        new_fill_ids = set(merged.new_fill_ids)
        for fill in snapshot.fills:
            if fill.gate_trade_id not in new_fill_ids:
                continue
            fee = max(fill.fee_amount, Decimal(0))
            rebate = max(-fill.fee_amount, Decimal(0))
            self._ledger.record_fill(
                fill.gate_trade_id,
                fill.quantity,
                fee=fee,
                fee_currency=fill.fee_currency if fee else None,
                rebate=rebate,
                rebate_currency=fill.fee_currency if rebate else None,
            )
            self.audit_path.append("fill.observed")
        if new_fill_ids:
            plan = self._coordinator.plan_owned_quantity(
                self.protection,
                intent_id=self._intent_id,
                authoritative_owned=self._ledger.ledger_owned,
                target_count=self._target_count,
                quantity_quantum=self._quantity_quantum,
                quantity_unit=self._quantity_unit,
            )
            self.plans.append(plan)
            self.protection = ProtectionSnapshot(
                intent_id=self._intent_id,
                generation=plan.generation,
                protected_quantity=plan.desired_quantity,
                next_exit_sequence=len(self.plans),
                active_stop_exchange_order_id=(
                    f"authoritative-stop-{len(self.plans)}"
                ),
                pending_stop_exchange_order_id=None,
                latched_critical=False,
            )
            self.audit_path.append("protection.generation.changed")
        return replace(
            merged,
            authoritative_owned_quantity=self._ledger.ledger_owned,
            protection_generation=(
                None if self.protection is None else self.protection.generation
            ),
        )

    async def defer(
        self,
        claim: ReconciliationClaim,
        *,
        now,
        next_poll_at,
        error_label: str,
    ) -> None:
        await self._delegate.defer(
            claim,
            now=now,
            next_poll_at=next_poll_at,
            error_label=error_label,
        )


def _fill(
    fill_id: str,
    quantity: Decimal,
    event_time: str,
    *,
    fee_amount: Decimal,
    fee_currency: str,
) -> NormalizedGateFill:
    return NormalizedGateFill(
        gate_trade_id=fill_id,
        quantity=quantity,
        price=Decimal("99.5"),
        fee_amount=fee_amount,
        fee_currency=fee_currency,
        event_time=Decimal(event_time),
    )


def _snapshot(
    context: ReconciliationContext,
    state: VenueOrderState,
    fills: tuple[NormalizedGateFill, ...],
    *,
    observed_after: int,
) -> GateAuthoritativeOrderSnapshot:
    cumulative = sum((fill.quantity for fill in fills), Decimal(0))
    return GateAuthoritativeOrderSnapshot.build(
        gate_order_id=context.gate_order_id or "9001",
        client_text=context.client_text,
        venue_state=state,
        requested_venue_quantity=context.requested_venue_quantity,
        cumulative_venue_fill=cumulative,
        left_venue_quantity=context.requested_venue_quantity - cumulative,
        fills=fills,
        finish_as="filled" if state is VenueOrderState.FILLED else None,
        observed_at=NOW + timedelta(seconds=observed_after),
    )


def _report_context(prepared, confirmed) -> ReportContext:
    remaining = dict(prepared.preview.limit_remaining)
    return ReportContext(
        environment=prepared.preview.environment,
        mode=prepared.preview.mode,
        market=prepared.preview.market,
        masked_account=prepared.preview.masked_subaccount,
        live_locked=prepared.preview.live_locked,
        live_epoch=prepared.preview.live_epoch,
        risk_policy_epoch=confirmed.outbox.risk_policy_epoch,
        risk_policy_version=prepared.preview.risk_policy_version,
        risk_limits=tuple(
            RiskLimitStatus(name, utilization, remaining[name])
            for name, utilization in prepared.preview.limit_utilization
        ),
    )


async def test_manual_order_reconciles_and_protects_without_resubmission() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    assert await harness.service.dispatch_once() is DispatchOutcome.ACKED

    submitted = harness.store.gate_results[confirmed.outbox.exchange_order_id]
    assert submitted.venue_state is VenueOrderState.WORKING
    requested = submitted.requested_venue_quantity
    quantum = prepared.preview.venue_quantity_quantum
    partial = quantum * (int(requested / quantum) // 2)
    first_fill = _fill(
        "9101",
        partial,
        "1784246401",
        fee_amount=quantum,
        fee_currency=prepared.preview.base_asset,
    )
    second_fill = _fill(
        "9102",
        requested - partial,
        "1784246402",
        fee_amount=Decimal("0.05"),
        fee_currency="USDT",
    )
    context = ReconciliationContext(
        exchange_order_id=submitted.exchange_order_id,
        gate_order_id=submitted.gate_order_id,
        client_text=submitted.client_text,
        prior_submission_outcome=GateSubmissionOutcome.RECONCILED_OPEN,
        requested_venue_quantity=requested,
        venue_quantity_unit=submitted.quantity_unit,
        quanto_multiplier=submitted.quanto_multiplier,
    )
    partial_snapshot = _snapshot(
        context,
        VenueOrderState.PARTIALLY_FILLED,
        (first_fill,),
        observed_after=1,
    )
    full_snapshot = _snapshot(
        context,
        VenueOrderState.FILLED,
        (first_fill, second_fill),
        observed_after=2,
    )
    durable_reconciliation = InMemoryOrderReconciliationRepository(((context, NOW),))
    repository = ProtectedReconciliationRepository(
        durable_reconciliation,
        intent_id=confirmed.intent.intent_id,
        base_asset=prepared.preview.base_asset,
        target_count=len(prepared.preview.targets),
        quantity_quantum=quantum,
        quantity_unit=submitted.quantity_unit,
        audit_path=harness.store.manual_audit_events,
    )
    reader = SnapshotReader(
        (
            GateOrderReadResult(
                outcome=GateSubmissionOutcome.RECONCILED_PARTIAL,
                snapshot=partial_snapshot,
            ),
            GateOrderReadResult(
                outcome=GateSubmissionOutcome.RECONCILED_TERMINAL,
                snapshot=full_snapshot,
            ),
            GateOrderReadResult(
                outcome=GateSubmissionOutcome.RECONCILED_TERMINAL,
                snapshot=full_snapshot,
            ),
        )
    )
    moments = iter(
        (
            NOW,
            NOW + timedelta(seconds=1),
            NOW + timedelta(seconds=2),
        )
    )
    reconciler = OrderReconciler(
        repository=repository,
        reader=reader,
        owner="journey-reconciler",
        clock=lambda: next(moments),
        poll_after=timedelta(seconds=1),
        fill_stability_window=timedelta(0),
    )

    partial_result = await reconciler.reconcile_once()
    full_result = await reconciler.reconcile_once()
    terminal = await reconciler.reconcile_once()

    assert partial_result is not None
    assert partial_result.new_fill_ids == ("9101",)
    assert partial_result.protection_generation == 1
    assert partial_result.authoritative_owned_quantity == partial - quantum
    assert full_result is not None
    assert full_result.new_fill_ids == ("9102",)
    assert full_result.protection_generation == 1
    assert len(repository.plans) == 2
    assert repository.plans[0].create_before_cancel is False
    assert repository.plans[1].create_before_cancel is True
    assert repository.plans[1].desired_quantity == requested - quantum
    assert terminal is not None
    assert terminal.completed
    assert terminal.protection_generation == 1
    assert terminal.new_fill_ids == ()
    assert harness.gate.submit_calls == 1
    assert reader.post_calls == 0

    final_result = GateOrderResult.build(
        exchange_order_id=submitted.exchange_order_id,
        client_text=submitted.client_text,
        logical_submission_hash=submitted.logical_submission_hash,
        gate_order_id=submitted.gate_order_id,
        venue_state=VenueOrderState.FILLED,
        requested_venue_quantity=requested,
        cumulative_venue_fill=requested,
        order_left_venue_quantity=Decimal(0),
        quantity_unit=submitted.quantity_unit,
        quanto_multiplier=submitted.quanto_multiplier,
        fills=(first_fill, second_fill),
        finish_as="filled",
        disposition=GateOrderDisposition.ACCEPTED,
    )
    report = trade_report_from_gate_result(
        context=_report_context(prepared, confirmed),
        symbol=prepared.preview.symbol,
        side=OrderSide.BUY,
        result=final_result,
        reference_price=prepared.preview.effective_entries[0],
        planned_loss=prepared.preview.planned_loss,
        gap_stressed_loss=prepared.preview.gap_stressed_loss,
        funding=Decimal(0),
        realized_pnl=Decimal(0),
        unrealized_pnl=Decimal(0),
        latency_ms=2_000,
    )
    rendered = render_trade_report(report)
    assert report.order_status is OrderReportStatus.FILLED
    assert report.health is ReportHealth.HEALTHY
    assert tuple(item.currency for item in report.fee_breakdown) == ("SYN", "USDT")
    assert report.fee_usdt_equivalent == Decimal("0.1495")
    assert "SYN" in rendered and "USDT" in rendered
    assert HASHED_ACCOUNT not in rendered
    assert AUTHORIZED_PRINCIPAL_REF not in rendered
    assert AUTHORIZED_CHAT_REF not in rendered
    assert tuple(repository.audit_path) == (
        "telegram.receipt.accepted",
        "parser.result.accepted",
        "preview.issued",
        "confirmation.consumed",
        "intent.persisted",
        "gate.result.reconciled",
        "gate.result.reconciled",
        "fill.observed",
        "protection.generation.changed",
        "gate.result.reconciled",
        "fill.observed",
        "protection.generation.changed",
    )
