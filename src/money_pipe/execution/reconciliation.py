"""Durable, fenced reconciliation of acknowledged Gate orders."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from money_pipe.domain.enums import VenueQuantityUnit
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc
from money_pipe.execution.gate_result import (
    GateAuthoritativeOrderSnapshot,
    GateOrderReadResult,
    GateSubmissionOutcome,
    VenueOrderState,
)

_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,199}\Z")
_ERROR_LABEL = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")


class ReconciliationError(SafeDomainError):
    """A reconciliation claim or authoritative snapshot is unsafe."""


class StaleReconciliationClaimError(ReconciliationError):
    """A worker attempted to merge after losing its fencing token."""


@dataclass(frozen=True, slots=True)
class ReconciliationClaim:
    exchange_order_id: str
    lease_owner: str
    lease_until: datetime
    fencing_token: int

    def __post_init__(self) -> None:
        _require_uuid(self.exchange_order_id)
        if not isinstance(self.lease_owner, str) or _OWNER.fullmatch(self.lease_owner) is None:
            raise ReconciliationError("canonical_reconciliation_owner_required")
        try:
            ensure_utc(self.lease_until)
        except TypeError, ValueError:
            raise ReconciliationError("utc_reconciliation_lease_required") from None
        if (
            isinstance(self.fencing_token, bool)
            or not isinstance(self.fencing_token, int)
            or self.fencing_token <= 0
        ):
            raise ReconciliationError("positive_reconciliation_fence_required")


@dataclass(frozen=True, slots=True)
class ReconciliationContext:
    exchange_order_id: str
    gate_order_id: str | None
    client_text: str
    prior_submission_outcome: GateSubmissionOutcome
    requested_venue_quantity: Decimal
    venue_quantity_unit: VenueQuantityUnit
    quanto_multiplier: Decimal | None
    payload_ref: str | None = None
    submission_sequence: int | None = None
    request_started_at: datetime | None = None
    fixed_request_expiry: datetime | None = None

    def __post_init__(self) -> None:
        _require_uuid(self.exchange_order_id)
        if self.gate_order_id is not None and (
            not isinstance(self.gate_order_id, str)
            or not self.gate_order_id.isascii()
            or not self.gate_order_id.isdigit()
        ):
            raise ReconciliationError("canonical_gate_order_id_required")
        if (
            not isinstance(self.client_text, str)
            or not self.client_text.startswith("t-h1")
            or len(self.client_text) != 30
        ):
            raise ReconciliationError("canonical_gate_client_text_required")
        if not isinstance(self.prior_submission_outcome, GateSubmissionOutcome):
            raise ReconciliationError("prior_submission_outcome_required")
        _positive_decimal(
            self.requested_venue_quantity,
            "positive_requested_venue_quantity_required",
        )
        if not isinstance(self.venue_quantity_unit, VenueQuantityUnit):
            raise ReconciliationError("venue_quantity_unit_required")
        if self.quanto_multiplier is not None:
            _positive_decimal(
                self.quanto_multiplier,
                "positive_quanto_multiplier_required",
            )
        if (
            self.venue_quantity_unit is VenueQuantityUnit.BASE_ASSET
            and self.quanto_multiplier not in {None, Decimal(1)}
        ):
            raise ReconciliationError("base_asset_multiplier_must_be_one")
        if (
            self.venue_quantity_unit is VenueQuantityUnit.CONTRACT
            and self.quanto_multiplier is None
        ):
            raise ReconciliationError("contract_multiplier_required")
        if self.submission_sequence is not None and (
            isinstance(self.submission_sequence, bool)
            or not isinstance(self.submission_sequence, int)
            or self.submission_sequence < 0
        ):
            raise ReconciliationError("nonnegative_submission_sequence_required")
        for value in (self.request_started_at, self.fixed_request_expiry):
            if value is not None:
                try:
                    ensure_utc(value)
                except TypeError, ValueError:
                    raise ReconciliationError("utc_reconciliation_context_required") from None


@dataclass(frozen=True, slots=True)
class ReconciliationMergeResult:
    exchange_order_id: str
    venue_state: VenueOrderState
    new_fill_ids: tuple[str, ...]
    authoritative_owned_quantity: Decimal
    protection_generation: int | None
    completed: bool
    next_poll_at: datetime | None

    def __post_init__(self) -> None:
        _require_uuid(self.exchange_order_id)
        if not isinstance(self.venue_state, VenueOrderState):
            raise ReconciliationError("venue_order_state_required")
        if not isinstance(self.new_fill_ids, tuple) or len(set(self.new_fill_ids)) != len(
            self.new_fill_ids
        ):
            raise ReconciliationError("canonical_new_fill_ids_required")
        _nonnegative_decimal(
            self.authoritative_owned_quantity,
            "nonnegative_authoritative_owned_required",
        )
        if self.protection_generation is not None and (
            isinstance(self.protection_generation, bool)
            or not isinstance(self.protection_generation, int)
            or self.protection_generation <= 0
        ):
            raise ReconciliationError("positive_protection_generation_required")
        if not isinstance(self.completed, bool):
            raise ReconciliationError("boolean_reconciliation_completion_required")
        if (self.completed and self.next_poll_at is not None) or (
            not self.completed and self.next_poll_at is None
        ):
            raise ReconciliationError("reconciliation_schedule_mismatch")


class OrderReconciliationRepository(Protocol):
    async def schedule(
        self,
        exchange_order_id: str,
        *,
        next_poll_at: datetime,
    ) -> None: ...

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> ReconciliationClaim | None: ...

    async def load_context(
        self,
        claim: ReconciliationClaim,
    ) -> ReconciliationContext: ...

    async def merge_snapshot(
        self,
        claim: ReconciliationClaim,
        snapshot: GateAuthoritativeOrderSnapshot,
        *,
        now: datetime,
        poll_after: timedelta,
        fill_stability_window: timedelta,
    ) -> ReconciliationMergeResult: ...

    async def defer(
        self,
        claim: ReconciliationClaim,
        *,
        now: datetime,
        next_poll_at: datetime,
        error_label: str,
    ) -> None: ...


class GateOrderReader(Protocol):
    async def read_order(
        self,
        context: ReconciliationContext,
    ) -> GateOrderReadResult: ...


class OrderReconciler:
    """Claim one due order and merge only authoritative REST evidence."""

    __slots__ = (
        "_clock",
        "_fill_stability_window",
        "_lease",
        "_owner",
        "_poll_after",
        "_reader",
        "_repository",
    )

    def __init__(
        self,
        *,
        repository: OrderReconciliationRepository,
        reader: GateOrderReader,
        owner: str,
        clock,
        lease: timedelta = timedelta(seconds=30),
        poll_after: timedelta = timedelta(seconds=5),
        fill_stability_window: timedelta = timedelta(seconds=30),
    ) -> None:
        if not isinstance(owner, str) or _OWNER.fullmatch(owner) is None:
            raise ReconciliationError("canonical_reconciliation_owner_required")
        if lease <= timedelta(0) or poll_after <= timedelta(0):
            raise ReconciliationError("positive_reconciliation_interval_required")
        if fill_stability_window < timedelta(0):
            raise ReconciliationError("nonnegative_fill_stability_window_required")
        self._repository = repository
        self._reader = reader
        self._owner = owner
        self._clock = clock
        self._lease = lease
        self._poll_after = poll_after
        self._fill_stability_window = fill_stability_window

    async def reconcile_once(self) -> ReconciliationMergeResult | None:
        now = ensure_utc(self._clock())
        claim = await self._repository.claim_next(
            self._owner,
            now=now,
            lease=self._lease,
        )
        if claim is None:
            return None
        context = await self._repository.load_context(claim)
        try:
            observed = await self._reader.read_order(context)
        except Exception:
            await self._repository.defer(
                claim,
                now=now,
                next_poll_at=now + self._poll_after,
                error_label="READ_UNAVAILABLE",
            )
            return None
        if observed.outcome is GateSubmissionOutcome.READ_UNAVAILABLE:
            await self._repository.defer(
                claim,
                now=now,
                next_poll_at=now + self._poll_after,
                error_label=observed.error_label or "READ_UNAVAILABLE",
            )
            return None
        if observed.snapshot is None:
            await self._repository.defer(
                claim,
                now=now,
                next_poll_at=now + self._poll_after,
                error_label="AUTHORITATIVE_SNAPSHOT_UNAVAILABLE",
            )
            return None
        return await self._repository.merge_snapshot(
            claim,
            observed.snapshot,
            now=now,
            poll_after=self._poll_after,
            fill_stability_window=self._fill_stability_window,
        )


@dataclass(slots=True)
class _MemoryReconciliationRow:
    context: ReconciliationContext
    next_poll_at: datetime | None
    lease_owner: str | None = None
    lease_until: datetime | None = None
    fencing_token: int = 0
    fill_stable_after: datetime | None = None
    last_snapshot_hash: str | None = None
    same_snapshot_count: int = 0
    last_error_label: str | None = None
    completed_at: datetime | None = None
    fill_ids: tuple[str, ...] = ()


class InMemoryOrderReconciliationRepository:
    """Deterministic reference adapter for leases, dedupe, and terminal stability."""

    __slots__ = ("_lock", "_rows")

    def __init__(
        self,
        contexts: tuple[tuple[ReconciliationContext, datetime], ...] = (),
    ) -> None:
        self._lock = asyncio.Lock()
        self._rows = {
            context.exchange_order_id: _MemoryReconciliationRow(
                context=context,
                next_poll_at=ensure_utc(next_poll_at),
            )
            for context, next_poll_at in contexts
        }
        if len(self._rows) != len(contexts):
            raise ReconciliationError("duplicate_reconciliation_order")

    async def register(
        self,
        context: ReconciliationContext,
        *,
        next_poll_at: datetime,
    ) -> None:
        async with self._lock:
            current = self._rows.get(context.exchange_order_id)
            if current is not None and current.context != context:
                raise ReconciliationError("conflicting_reconciliation_context")
            if current is None:
                self._rows[context.exchange_order_id] = _MemoryReconciliationRow(
                    context=context,
                    next_poll_at=ensure_utc(next_poll_at),
                )

    async def schedule(
        self,
        exchange_order_id: str,
        *,
        next_poll_at: datetime,
    ) -> None:
        _require_uuid(exchange_order_id)
        due = ensure_utc(next_poll_at)
        async with self._lock:
            row = self._rows.get(exchange_order_id)
            if row is None:
                raise ReconciliationError("reconciliation_context_not_found")
            if row.completed_at is None and (
                row.next_poll_at is None or due < row.next_poll_at
            ):
                row.next_poll_at = due

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> ReconciliationClaim | None:
        if not isinstance(owner, str) or _OWNER.fullmatch(owner) is None:
            raise ReconciliationError("canonical_reconciliation_owner_required")
        current = ensure_utc(now)
        if lease <= timedelta(0):
            raise ReconciliationError("positive_reconciliation_lease_required")
        async with self._lock:
            candidates = [
                row
                for row in self._rows.values()
                if row.completed_at is None
                and row.next_poll_at is not None
                and row.next_poll_at <= current
                and (row.lease_until is None or row.lease_until <= current)
            ]
            if not candidates:
                return None
            row = min(
                candidates,
                key=lambda candidate: (
                    candidate.next_poll_at,
                    candidate.context.exchange_order_id,
                ),
            )
            row.lease_owner = owner
            row.lease_until = current + lease
            row.fencing_token += 1
            return ReconciliationClaim(
                exchange_order_id=row.context.exchange_order_id,
                lease_owner=owner,
                lease_until=row.lease_until,
                fencing_token=row.fencing_token,
            )

    async def load_context(
        self,
        claim: ReconciliationClaim,
    ) -> ReconciliationContext:
        async with self._lock:
            row = self._require_claim(claim)
            return row.context

    async def merge_snapshot(
        self,
        claim: ReconciliationClaim,
        snapshot: GateAuthoritativeOrderSnapshot,
        *,
        now: datetime,
        poll_after: timedelta,
        fill_stability_window: timedelta,
    ) -> ReconciliationMergeResult:
        current = ensure_utc(now)
        if poll_after <= timedelta(0) or fill_stability_window < timedelta(0):
            raise ReconciliationError("valid_reconciliation_intervals_required")
        async with self._lock:
            row = self._require_claim(claim)
            context = row.context
            if (
                snapshot.client_text != context.client_text
                or (
                    context.gate_order_id is not None
                    and snapshot.gate_order_id != context.gate_order_id
                )
                or snapshot.requested_venue_quantity
                != context.requested_venue_quantity
            ):
                raise ReconciliationError("reconciliation_snapshot_binding_mismatch")
            known = set(row.fill_ids)
            new_fill_ids = tuple(
                fill.gate_trade_id
                for fill in snapshot.fills
                if fill.gate_trade_id not in known
            )
            row.fill_ids = tuple(
                dict.fromkeys((*row.fill_ids, *(fill.gate_trade_id for fill in snapshot.fills)))
            )
            terminal = snapshot.venue_state in {
                VenueOrderState.FILLED,
                VenueOrderState.CANCELLED,
                VenueOrderState.FAILED,
                VenueOrderState.LIQUIDATED,
                VenueOrderState.AUTO_DELEVERAGED,
            }
            if snapshot.snapshot_hash != row.last_snapshot_hash:
                row.last_snapshot_hash = snapshot.snapshot_hash
                row.same_snapshot_count = 1
                row.fill_stable_after = (
                    current + fill_stability_window if terminal else None
                )
            else:
                row.same_snapshot_count += 1
                if terminal and row.fill_stable_after is None:
                    row.fill_stable_after = current + fill_stability_window
            completed = (
                terminal
                and row.fill_stable_after is not None
                and current >= row.fill_stable_after
                and row.same_snapshot_count >= 2
            )
            row.lease_owner = None
            row.lease_until = None
            row.last_error_label = None
            row.completed_at = current if completed else None
            row.next_poll_at = None if completed else current + poll_after
            multiplier = context.quanto_multiplier or Decimal(1)
            return ReconciliationMergeResult(
                exchange_order_id=context.exchange_order_id,
                venue_state=snapshot.venue_state,
                new_fill_ids=new_fill_ids,
                authoritative_owned_quantity=(
                    snapshot.cumulative_venue_fill * multiplier
                ),
                protection_generation=None,
                completed=completed,
                next_poll_at=row.next_poll_at,
            )

    async def defer(
        self,
        claim: ReconciliationClaim,
        *,
        now: datetime,
        next_poll_at: datetime,
        error_label: str,
    ) -> None:
        current = ensure_utc(now)
        due = ensure_utc(next_poll_at)
        if due <= current:
            raise ReconciliationError("future_reconciliation_poll_required")
        if (
            not isinstance(error_label, str)
            or _ERROR_LABEL.fullmatch(error_label) is None
        ):
            raise ReconciliationError("canonical_reconciliation_error_required")
        async with self._lock:
            row = self._require_claim(claim)
            row.lease_owner = None
            row.lease_until = None
            row.next_poll_at = due
            row.last_error_label = error_label

    async def websocket_hint(
        self,
        exchange_order_id: str,
        *,
        hinted_at: datetime,
    ) -> None:
        """Advance polling only; never merge websocket payload as authority."""
        await self.schedule(exchange_order_id, next_poll_at=hinted_at)

    async def row_state(self, exchange_order_id: str) -> _MemoryReconciliationRow:
        async with self._lock:
            row = self._rows.get(exchange_order_id)
            if row is None:
                raise ReconciliationError("reconciliation_context_not_found")
            return _MemoryReconciliationRow(
                context=row.context,
                next_poll_at=row.next_poll_at,
                lease_owner=row.lease_owner,
                lease_until=row.lease_until,
                fencing_token=row.fencing_token,
                fill_stable_after=row.fill_stable_after,
                last_snapshot_hash=row.last_snapshot_hash,
                same_snapshot_count=row.same_snapshot_count,
                last_error_label=row.last_error_label,
                completed_at=row.completed_at,
                fill_ids=row.fill_ids,
            )

    def _require_claim(
        self,
        claim: ReconciliationClaim,
    ) -> _MemoryReconciliationRow:
        row = self._rows.get(claim.exchange_order_id)
        if (
            row is None
            or row.lease_owner != claim.lease_owner
            or row.lease_until != claim.lease_until
            or row.fencing_token != claim.fencing_token
        ):
            raise StaleReconciliationClaimError("stale_reconciliation_claim")
        return row


def _require_uuid(value: str) -> None:
    try:
        parsed = UUID(value)
    except AttributeError, TypeError, ValueError:
        raise ReconciliationError("canonical_exchange_order_id_required") from None
    if str(parsed) != value:
        raise ReconciliationError("canonical_exchange_order_id_required")


def _positive_decimal(value: Decimal, code: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ReconciliationError(code)


def _nonnegative_decimal(value: Decimal, code: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ReconciliationError(code)


@dataclass(frozen=True, slots=True)
class ReconnectState:
    """Restart/reconnect projection; only REST merge may change trading facts."""

    environment: str
    hashed_account: str
    known_fill_ids: tuple[str, ...] = ()
    internal_order_states: tuple[tuple[str, str], ...] = ()
    event_watermark: datetime | None = None
    last_ws_hint_at: datetime | None = None
    disconnected_at: datetime | None = None
    risk_blocked: bool = False

    def __post_init__(self) -> None:
        from money_pipe.config import is_canonical_sha256_reference

        if self.environment not in {"TESTNET", "LIVE"} or not (
            is_canonical_sha256_reference(self.hashed_account)
        ):
            raise ReconciliationError("canonical_reconnect_account_required")
        if (
            not isinstance(self.known_fill_ids, tuple)
            or len(set(self.known_fill_ids)) != len(self.known_fill_ids)
            or not all(isinstance(value, str) and value for value in self.known_fill_ids)
        ):
            raise ReconciliationError("canonical_reconnect_fill_ids_required")
        order_ids = [row[0] for row in self.internal_order_states]
        if (
            not isinstance(self.internal_order_states, tuple)
            or len(set(order_ids)) != len(order_ids)
            or not all(
                isinstance(order_id, str)
                and bool(order_id)
                and state
                in {"WORKING", "PARTIALLY_FILLED", "FILLED", "CANCELLING", "CANCELLED", "FAILED"}
                for order_id, state in self.internal_order_states
            )
        ):
            raise ReconciliationError("canonical_reconnect_order_states_required")
        for value in (
            self.event_watermark,
            self.last_ws_hint_at,
            self.disconnected_at,
        ):
            if value is not None:
                try:
                    ensure_utc(value)
                except TypeError, ValueError:
                    raise ReconciliationError("utc_reconnect_state_required") from None
        if not isinstance(self.risk_blocked, bool):
            raise ReconciliationError("boolean_reconnect_block_required")


@dataclass(frozen=True, slots=True)
class ReconnectMergeResult:
    state: ReconnectState
    new_fill_ids: tuple[str, ...]
    mismatch_codes: tuple[str, ...]
    orphan_order_ids: tuple[str, ...]
    orphan_position_ids: tuple[str, ...]
    auto_cancel_order_ids: tuple[str, ...]
    adopted_position_ids: tuple[str, ...]
    risk_blocked: bool
    rebuild_deadline_missed: bool


class ReconnectReconciler:
    """Merge overlapping REST truth after disconnect while fail-closing orphans."""

    __slots__ = ("_overlap", "_rebuild_deadline")

    def __init__(
        self,
        *,
        overlap: timedelta = timedelta(minutes=2),
        rebuild_deadline: timedelta = timedelta(minutes=2),
    ) -> None:
        if overlap <= timedelta(0) or rebuild_deadline <= timedelta(0):
            raise ReconciliationError("positive_reconnect_window_required")
        self._overlap = overlap
        self._rebuild_deadline = rebuild_deadline

    def observe_websocket_hint(
        self,
        state: ReconnectState,
        hint,
    ) -> ReconnectState:
        """Record liveness only; order, fill, and watermark facts remain untouched."""
        from money_pipe.exchange.gate.events import GateWebSocketHint

        if not isinstance(state, ReconnectState) or not isinstance(hint, GateWebSocketHint):
            raise ReconciliationError("reconnect_state_and_hint_required")
        if state.last_ws_hint_at is not None and hint.observed_at < state.last_ws_hint_at:
            raise ReconciliationError("websocket_hint_time_regression")
        return replace(state, last_ws_hint_at=hint.observed_at)

    def mark_disconnected(
        self,
        state: ReconnectState,
        *,
        at: datetime,
    ) -> ReconnectState:
        if not isinstance(state, ReconnectState):
            raise ReconciliationError("reconnect_state_required")
        current = ensure_utc(at)
        if state.disconnected_at is not None:
            return replace(state, risk_blocked=True)
        return replace(state, disconnected_at=current, risk_blocked=True)

    def merge(
        self,
        state: ReconnectState,
        snapshot,
        *,
        now: datetime,
    ) -> ReconnectMergeResult:
        """Apply only a complete REST snapshot and deduplicate overlapping fills."""
        from money_pipe.exchange.gate.events import GateAccountSnapshot

        if not isinstance(state, ReconnectState) or not isinstance(
            snapshot, GateAccountSnapshot
        ):
            raise ReconciliationError("reconnect_state_and_snapshot_required")
        if (
            snapshot.environment != state.environment
            or snapshot.hashed_account != state.hashed_account
        ):
            raise ReconciliationError("reconnect_account_binding_mismatch")
        current = ensure_utc(now)
        if snapshot.captured_at > current:
            raise ReconciliationError("future_gate_snapshot_forbidden")

        mismatch: list[str] = []
        if (
            state.event_watermark is not None
            and snapshot.overlap_from > state.event_watermark - self._overlap
        ):
            mismatch.append("INSUFFICIENT_FILL_OVERLAP")

        known = set(state.known_fill_ids)
        ordered_fills = sorted(
            snapshot.fills,
            key=lambda fill: (fill.occurred_at, fill.trade_id),
        )
        new_fill_ids = tuple(
            fill.trade_id for fill in ordered_fills if fill.trade_id not in known
        )
        merged_fill_ids = tuple((*state.known_fill_ids, *new_fill_ids))

        internal = dict(state.internal_order_states)
        venue_ids: set[str] = set()
        orphan_order_ids: list[str] = []
        for order in sorted(snapshot.orders, key=lambda row: row.order_id):
            venue_ids.add(order.order_id)
            if not order.bot_owned:
                orphan_order_ids.append(order.order_id)
                continue
            internal[order.order_id] = order.state
        for order_id, order_state in state.internal_order_states:
            if order_id not in venue_ids and order_state not in {"FILLED", "CANCELLED", "FAILED"}:
                mismatch.append(f"MISSING_VENUE_ORDER:{order_id}")

        orphan_position_ids = tuple(
            sorted(
                position.contract
                for position in snapshot.positions
                if not position.bot_owned and not position.signed_size.is_zero()
            )
        )
        if any(position.liquidation for position in snapshot.positions):
            mismatch.append("LIQUIDATION")
        if any(position.adl for position in snapshot.positions):
            mismatch.append("AUTO_DELEVERAGING")

        rebuild_deadline_missed = (
            state.disconnected_at is not None
            and current - state.disconnected_at > self._rebuild_deadline
        )
        if rebuild_deadline_missed:
            mismatch.append("REBUILD_DEADLINE_MISSED")

        watermark_candidates = [
            candidate
            for candidate in (
                state.event_watermark,
                *(fill.occurred_at for fill in ordered_fills),
            )
            if candidate is not None
        ]
        event_watermark = (
            max(watermark_candidates)
            if watermark_candidates
            else snapshot.captured_at
        )
        blocked = bool(mismatch or orphan_order_ids or orphan_position_ids)
        merged_state = ReconnectState(
            environment=state.environment,
            hashed_account=state.hashed_account,
            known_fill_ids=merged_fill_ids,
            internal_order_states=tuple(sorted(internal.items())),
            event_watermark=event_watermark,
            last_ws_hint_at=state.last_ws_hint_at,
            disconnected_at=state.disconnected_at if blocked else None,
            risk_blocked=blocked,
        )
        return ReconnectMergeResult(
            state=merged_state,
            new_fill_ids=new_fill_ids,
            mismatch_codes=tuple(mismatch),
            orphan_order_ids=tuple(orphan_order_ids),
            orphan_position_ids=orphan_position_ids,
            auto_cancel_order_ids=(),
            adopted_position_ids=(),
            risk_blocked=blocked,
            rebuild_deadline_missed=rebuild_deadline_missed,
        )
