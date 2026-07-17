"""Fail-closed, restart-safe state transitions for execution entities."""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Context, Decimal, DecimalException, Inexact, Rounded, localcontext
from threading import RLock

from money_pipe.domain.values import ensure_utc
from money_pipe.execution.models import (
    ExchangeOrder,
    ExchangeOrderState,
    Fill,
    IntentState,
    OrderIntent,
    OrderLeg,
    OrderLegState,
    VenueOrderState,
)

_MAX_INPUT_ADJUSTED_EXPONENT = 10_000
_MAX_INPUT_SIGNIFICANT_DIGITS = 32
_CALCULATION_PRECISION = 2 * _MAX_INPUT_ADJUSTED_EXPONENT + _MAX_INPUT_SIGNIFICANT_DIGITS + 2
_EXECUTION_DECIMAL_CONTEXT = Context(
    prec=_CALCULATION_PRECISION,
    Emin=-100_000,
    Emax=100_000,
)
_EXECUTION_DECIMAL_CONTEXT.traps[Inexact] = True
_EXECUTION_DECIMAL_CONTEXT.traps[Rounded] = True
_ORDER_VERSION_REGRESSION = "ORDER_VERSION_REGRESSION"


class InvalidStateTransitionError(ValueError):
    """Raised when an event is not permitted by a closed lifecycle graph."""


InvalidStateTransition = InvalidStateTransitionError


class ResumeEvidenceError(ValueError):
    """Raised when PAUSED recovery lacks current single-use authority."""


class ExecutionOwnershipError(ValueError):
    """Raised when an execution event is not owned by its registered intent graph."""


class OrderVersionConflictError(ValueError):
    """Raised when one exchange version has contradictory authoritative payloads."""


class CorruptSnapshotError(ValueError):
    """Raised when durable restart state violates execution invariants."""


class ExecutionArithmeticError(ValueError):
    """Raised before an exact Decimal mutation could become non-finite."""


class FillIdentityConflictError(ValueError):
    """Raised when one venue fill identity carries contradictory payloads."""


@dataclass(frozen=True, slots=True)
class ResumeEvidence:
    """Fresh reconciliation plus one approval bound to one paused intent version."""

    reconciliation_id: str
    approval_id: str
    intent_id: str
    paused_intent_version: int
    authoritative_revision: int
    reconciled_at: datetime
    approved_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        _require_ids(self.reconciliation_id, self.approval_id, self.intent_id)
        _require_nonnegative_int(self.paused_intent_version, "paused_version_nonnegative")
        _require_nonnegative_int(self.authoritative_revision, "authoritative_revision_nonnegative")
        ensure_utc(self.reconciled_at)
        ensure_utc(self.approved_at)
        ensure_utc(self.expires_at)
        if not self.reconciled_at <= self.approved_at <= self.expires_at:
            raise ValueError("resume_evidence_timestamp_order")


@dataclass(frozen=True, slots=True)
class ReconciliationWatermark:
    """Accepted authoritative reconciliation bound to a monotonic revision."""

    reconciliation_id: str
    authoritative_revision: int
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_ids(self.reconciliation_id)
        _require_nonnegative_int(self.authoritative_revision, "authoritative_revision_nonnegative")
        ensure_utc(self.occurred_at)


@dataclass(frozen=True, slots=True)
class OrderUpdate:
    """Versioned exchange-order update, distinct from an order's stable ID."""

    exchange_order_id: str
    exchange_update_id: str
    exchange_version: int
    state: VenueOrderState
    cumulative_fill: Decimal
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_ids(self.exchange_order_id, self.exchange_update_id)
        _require_nonnegative_int(self.exchange_version, "exchange_version_nonnegative")
        if not isinstance(self.state, VenueOrderState):
            raise ValueError("venue_order_state_required")
        _require_nonnegative_decimal(self.cumulative_fill, "order_fill_nonnegative")
        ensure_utc(self.occurred_at)

    @property
    def identity(self) -> tuple[str, str, int]:
        return (self.exchange_order_id, self.exchange_update_id, self.exchange_version)


@dataclass(frozen=True, slots=True)
class ExecutionSnapshot:
    """All durable state required to make restart replay deterministic."""

    intent: OrderIntent
    legs: tuple[OrderLeg, ...]
    orders: tuple[ExchangeOrder, ...]
    fills: tuple[Fill, ...]
    order_updates: tuple[OrderUpdate, ...]
    reconciliations: tuple[ReconciliationWatermark, ...]
    used_resume_approval_ids: frozenset[str]
    clock_skew_event_ids: frozenset[str]
    authoritative_revision: int
    paused_authoritative_revision: int | None
    filled_quantity: Decimal


_INTENT_TRANSITIONS: dict[IntentState, frozenset[IntentState]] = {
    IntentState.RECEIVED: frozenset(
        {IntentState.PARSED, IntentState.PAUSED, IntentState.FAILED, IntentState.LATCHED_CRITICAL}
    ),
    IntentState.PARSED: frozenset(
        {
            IntentState.VALIDATED,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.VALIDATED: frozenset(
        {
            IntentState.PREVIEWED,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.PREVIEWED: frozenset(
        {
            IntentState.CONFIRMED,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.CONFIRMED: frozenset(
        {
            IntentState.PERSISTED,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.PERSISTED: frozenset(
        {
            IntentState.SUBMITTING,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.SUBMITTING: frozenset(
        {
            IntentState.WORKING,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.WORKING: frozenset(
        {
            IntentState.PARTIALLY_FILLED,
            IntentState.CANCELLING,
            IntentState.EXITING,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.PARTIALLY_FILLED: frozenset(
        {
            IntentState.COMPLETED,
            IntentState.CANCELLING,
            IntentState.EXITING,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.CANCELLING: frozenset(
        {
            IntentState.CANCELLED,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.COMPLETED: frozenset(
        {
            IntentState.EXITING,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.EXITING: frozenset(
        {
            IntentState.COMPLETED,
            IntentState.PAUSED,
            IntentState.FAILED,
            IntentState.LATCHED_CRITICAL,
        }
    ),
    IntentState.PAUSED: frozenset(
        {IntentState.VALIDATED, IntentState.FAILED, IntentState.LATCHED_CRITICAL}
    ),
    IntentState.CANCELLED: frozenset(),
    IntentState.FAILED: frozenset(),
    IntentState.LATCHED_CRITICAL: frozenset(),
}

_LEG_TRANSITIONS: dict[OrderLegState, frozenset[OrderLegState]] = {
    OrderLegState.PLANNED: frozenset(
        {OrderLegState.SUBMITTING, OrderLegState.FAILED, OrderLegState.LATCHED_CRITICAL}
    ),
    OrderLegState.SUBMITTING: frozenset(
        {
            OrderLegState.WORKING,
            OrderLegState.PARTIALLY_FILLED,
            OrderLegState.FILLED,
            OrderLegState.FAILED,
            OrderLegState.LATCHED_CRITICAL,
        }
    ),
    OrderLegState.WORKING: frozenset(
        {
            OrderLegState.PARTIALLY_FILLED,
            OrderLegState.FILLED,
            OrderLegState.CANCELLING,
            OrderLegState.FAILED,
            OrderLegState.LATCHED_CRITICAL,
        }
    ),
    OrderLegState.PARTIALLY_FILLED: frozenset(
        {
            OrderLegState.FILLED,
            OrderLegState.CANCELLING,
            OrderLegState.EXITING,
            OrderLegState.FAILED,
            OrderLegState.LATCHED_CRITICAL,
        }
    ),
    OrderLegState.FILLED: frozenset(
        {OrderLegState.EXITING, OrderLegState.EXITED, OrderLegState.LATCHED_CRITICAL}
    ),
    OrderLegState.CANCELLING: frozenset(
        {
            OrderLegState.CANCELLED,
            OrderLegState.PARTIALLY_FILLED,
            OrderLegState.FILLED,
            OrderLegState.LATCHED_CRITICAL,
        }
    ),
    OrderLegState.EXITING: frozenset({OrderLegState.EXITED, OrderLegState.LATCHED_CRITICAL}),
    OrderLegState.CANCELLED: frozenset(),
    OrderLegState.EXITED: frozenset(),
    OrderLegState.FAILED: frozenset(),
    OrderLegState.LATCHED_CRITICAL: frozenset(),
}

_ORDER_TRANSITIONS: dict[ExchangeOrderState, frozenset[ExchangeOrderState]] = {
    ExchangeOrderState.CREATED: frozenset(
        {
            ExchangeOrderState.SUBMITTING,
            ExchangeOrderState.FAILED,
            ExchangeOrderState.LATCHED_CRITICAL,
        }
    ),
    ExchangeOrderState.SUBMITTING: frozenset(
        {
            ExchangeOrderState.WORKING,
            ExchangeOrderState.UNKNOWN_IN_FLIGHT,
            ExchangeOrderState.FAILED,
            ExchangeOrderState.LATCHED_CRITICAL,
        }
    ),
    ExchangeOrderState.UNKNOWN_IN_FLIGHT: frozenset(
        {ExchangeOrderState.RECONCILING, ExchangeOrderState.LATCHED_CRITICAL}
    ),
    ExchangeOrderState.RECONCILING: frozenset(
        {
            ExchangeOrderState.WORKING,
            ExchangeOrderState.PARTIALLY_FILLED,
            ExchangeOrderState.FILLED,
            ExchangeOrderState.CANCELLED,
            ExchangeOrderState.FAILED,
            ExchangeOrderState.LATCHED_CRITICAL,
        }
    ),
    ExchangeOrderState.WORKING: frozenset(
        {
            ExchangeOrderState.PARTIALLY_FILLED,
            ExchangeOrderState.FILLED,
            ExchangeOrderState.CANCELLING,
            ExchangeOrderState.FAILED,
            ExchangeOrderState.LATCHED_CRITICAL,
        }
    ),
    ExchangeOrderState.PARTIALLY_FILLED: frozenset(
        {
            ExchangeOrderState.FILLED,
            ExchangeOrderState.CANCELLING,
            ExchangeOrderState.FAILED,
            ExchangeOrderState.LATCHED_CRITICAL,
        }
    ),
    ExchangeOrderState.CANCELLING: frozenset(
        {
            ExchangeOrderState.CANCELLED,
            ExchangeOrderState.PARTIALLY_FILLED,
            ExchangeOrderState.FILLED,
            ExchangeOrderState.LATCHED_CRITICAL,
        }
    ),
    ExchangeOrderState.FILLED: frozenset(),
    ExchangeOrderState.CANCELLED: frozenset(),
    ExchangeOrderState.FAILED: frozenset(),
    ExchangeOrderState.LATCHED_CRITICAL: frozenset(),
}

_VENUE_ORDER_TRANSITIONS: dict[VenueOrderState, frozenset[VenueOrderState]] = {
    VenueOrderState.UNKNOWN: frozenset(
        {
            VenueOrderState.WORKING,
            VenueOrderState.PARTIALLY_FILLED,
            VenueOrderState.FILLED,
            VenueOrderState.CANCELLED,
            VenueOrderState.FAILED,
        }
    ),
    VenueOrderState.WORKING: frozenset(
        {
            VenueOrderState.PARTIALLY_FILLED,
            VenueOrderState.FILLED,
            VenueOrderState.CANCELLED,
            VenueOrderState.FAILED,
        }
    ),
    VenueOrderState.PARTIALLY_FILLED: frozenset(
        {VenueOrderState.FILLED, VenueOrderState.CANCELLED, VenueOrderState.FAILED}
    ),
    VenueOrderState.FILLED: frozenset(),
    VenueOrderState.CANCELLED: frozenset(),
    VenueOrderState.FAILED: frozenset(),
}

_LATE_LEG_STATES = frozenset(
    {
        OrderLegState.FILLED,
        OrderLegState.CANCELLED,
        OrderLegState.EXITED,
        OrderLegState.FAILED,
        OrderLegState.LATCHED_CRITICAL,
    }
)
_LATE_ORDER_STATES = frozenset(
    {
        ExchangeOrderState.FILLED,
        ExchangeOrderState.CANCELLED,
        ExchangeOrderState.FAILED,
        ExchangeOrderState.LATCHED_CRITICAL,
    }
)


class ExecutionStateMachine:
    """Apply closed transitions atomically and preserve replay identity across restarts."""

    __slots__ = (
        "_authoritative_revision",
        "_clock_skew_event_ids",
        "_filled_quantity",
        "_fills",
        "_intent",
        "_legs",
        "_lock",
        "_order_updates",
        "_order_version_payloads",
        "_orders",
        "_paused_authoritative_revision",
        "_reconciliations",
        "_used_resume_approval_ids",
    )

    def __init__(self, intent: OrderIntent) -> None:
        self._lock = RLock()
        self._intent = _copy_intent(intent)
        self._legs: dict[str, OrderLeg] = {}
        self._orders: dict[str, ExchangeOrder] = {}
        self._fills: dict[tuple[str, str, str], Fill] = {}
        self._order_updates: dict[tuple[str, str, int], OrderUpdate] = {}
        self._order_version_payloads: dict[tuple[str, int], tuple[VenueOrderState, Decimal]] = {}
        self._reconciliations: dict[str, ReconciliationWatermark] = {}
        self._used_resume_approval_ids: set[str] = set()
        self._clock_skew_event_ids: set[str] = set()
        self._authoritative_revision = 0
        self._paused_authoritative_revision = (
            0 if self._intent.state is IntentState.PAUSED else None
        )
        self._filled_quantity = Decimal(0)

    @classmethod
    def from_snapshot(cls, snapshot: ExecutionSnapshot) -> ExecutionStateMachine:
        restored = _validate_snapshot(snapshot)
        machine = cls(restored.intent)
        with machine._lock:
            machine._legs = {leg.leg_id: leg for leg in restored.legs}
            machine._orders = {order.exchange_order_id: order for order in restored.orders}
            machine._fills = {fill.identity: fill for fill in restored.fills}
            machine._order_updates = {update.identity: update for update in restored.order_updates}
            machine._reconciliations = {
                watermark.reconciliation_id: watermark for watermark in restored.reconciliations
            }
            machine._used_resume_approval_ids = set(restored.used_resume_approval_ids)
            machine._clock_skew_event_ids = set(restored.clock_skew_event_ids)
            machine._authoritative_revision = restored.authoritative_revision
            machine._paused_authoritative_revision = restored.paused_authoritative_revision
            machine._filled_quantity = restored.filled_quantity
            machine._order_version_payloads = {
                (order.exchange_order_id, order.version): (
                    _venue_state(order),
                    order.cumulative_fill,
                )
                for order in restored.orders
            }
            for update in restored.order_updates:
                machine._order_version_payloads[
                    (update.exchange_order_id, update.exchange_version)
                ] = (update.state, update.cumulative_fill)
        return machine

    @property
    def intent(self) -> OrderIntent:
        with self._lock:
            return deepcopy(self._intent)

    @property
    def filled_quantity(self) -> Decimal:
        with self._lock:
            return self._filled_quantity

    @property
    def fill_count(self) -> int:
        with self._lock:
            return len(self._fills)

    @property
    def authoritative_revision(self) -> int:
        with self._lock:
            return self._authoritative_revision

    @property
    def clock_skew_count(self) -> int:
        with self._lock:
            return len(self._clock_skew_event_ids)

    def register_leg(self, leg: OrderLeg) -> bool:
        candidate = _copy_leg(leg)
        with self._lock:
            if candidate.intent_id != self._intent.intent_id:
                raise ExecutionOwnershipError("leg_intent_ownership_mismatch")
            existing = self._legs.get(candidate.leg_id)
            if existing is not None:
                if existing == candidate:
                    return False
                raise ExecutionOwnershipError("leg_identity_conflict")
            self._legs[candidate.leg_id] = candidate
            return True

    def register_order(self, order: ExchangeOrder) -> bool:
        candidate = _copy_order(order)
        with self._lock:
            if candidate.intent_id != self._intent.intent_id:
                raise ExecutionOwnershipError("order_intent_ownership_mismatch")
            owned_leg = self._legs.get(candidate.leg_id)
            if owned_leg is None:
                raise ExecutionOwnershipError("order_leg_not_registered")
            if owned_leg.intent_id != candidate.intent_id:
                raise ExecutionOwnershipError("order_leg_ownership_mismatch")
            existing = self._orders.get(candidate.exchange_order_id)
            if existing is not None:
                if existing == candidate:
                    return False
                raise ExecutionOwnershipError("order_identity_conflict")
            self._orders[candidate.exchange_order_id] = candidate
            self._order_version_payloads[(candidate.exchange_order_id, candidate.version)] = (
                _venue_state(candidate),
                candidate.cumulative_fill,
            )
            return True

    def snapshot(self) -> ExecutionSnapshot:
        with self._lock:
            return ExecutionSnapshot(
                intent=deepcopy(self._intent),
                legs=tuple(deepcopy(self._legs[key]) for key in sorted(self._legs)),
                orders=tuple(deepcopy(self._orders[key]) for key in sorted(self._orders)),
                fills=tuple(deepcopy(self._fills[key]) for key in sorted(self._fills)),
                order_updates=tuple(
                    deepcopy(self._order_updates[key]) for key in sorted(self._order_updates)
                ),
                reconciliations=tuple(
                    deepcopy(self._reconciliations[key]) for key in sorted(self._reconciliations)
                ),
                used_resume_approval_ids=frozenset(self._used_resume_approval_ids),
                clock_skew_event_ids=frozenset(self._clock_skew_event_ids),
                authoritative_revision=self._authoritative_revision,
                paused_authoritative_revision=self._paused_authoritative_revision,
                filled_quantity=self._filled_quantity,
            )

    def record_authoritative_reconciliation(
        self,
        reconciliation_id: str,
        *,
        occurred_at: datetime,
    ) -> int:
        _require_ids(reconciliation_id)
        ensure_utc(occurred_at)
        with self._lock:
            existing = self._reconciliations.get(reconciliation_id)
            if existing is not None:
                if existing.occurred_at != occurred_at:
                    raise ResumeEvidenceError("reconciliation_identity_conflict")
                return existing.authoritative_revision
            if self._intent.state is not IntentState.PAUSED:
                raise ResumeEvidenceError("paused_reconciliation_required")
            revision = self._advance_authoritative_revision()
            self._reconciliations[reconciliation_id] = ReconciliationWatermark(
                reconciliation_id=reconciliation_id,
                authoritative_revision=revision,
                occurred_at=occurred_at,
            )
            return revision

    def transition_intent(
        self,
        target: IntentState,
        *,
        occurred_at: datetime,
        resume_evidence: ResumeEvidence | None = None,
    ) -> None:
        ensure_utc(occurred_at)
        with self._lock:
            _require_timestamp_not_before(occurred_at, self._intent.updated_at)
            _transition(
                self._intent.state,
                target,
                _INTENT_TRANSITIONS,
                "invalid_intent_transition",
            )
            approval_id: str | None = None
            if self._intent.state is IntentState.PAUSED and target is IntentState.VALIDATED:
                approval_id = self._validate_resume_evidence(resume_evidence, occurred_at)
            elif resume_evidence is not None:
                raise ResumeEvidenceError("unexpected_resume_evidence")
            self._intent.state = target
            self._intent.version += 1
            self._intent.updated_at = occurred_at
            if target is IntentState.PAUSED:
                self._paused_authoritative_revision = self._authoritative_revision
            elif self._intent.state is not IntentState.PAUSED:
                self._paused_authoritative_revision = None
            if approval_id is not None:
                self._used_resume_approval_ids.add(approval_id)

    def transition_leg(
        self,
        leg: OrderLeg,
        target: OrderLegState,
        *,
        occurred_at: datetime,
    ) -> None:
        ensure_utc(occurred_at)
        with self._lock:
            current = self._require_current_leg(leg)
            _require_timestamp_not_before(occurred_at, current.updated_at)
            _transition(current.state, target, _LEG_TRANSITIONS, "invalid_leg_transition")
            updated = replace(current, state=target, updated_at=occurred_at)
            self._legs[updated.leg_id] = updated
            leg.state = target
            leg.filled_quantity = updated.filled_quantity
            leg.updated_at = occurred_at

    def transition_order(
        self,
        order: ExchangeOrder,
        target: ExchangeOrderState,
        *,
        occurred_at: datetime,
    ) -> None:
        ensure_utc(occurred_at)
        with self._lock:
            current = self._require_current_order(order)
            _require_timestamp_not_before(occurred_at, current.updated_at)
            _transition(current.state, target, _ORDER_TRANSITIONS, "invalid_order_transition")
            updated = replace(current, state=target, updated_at=occurred_at)
            self._orders[updated.exchange_order_id] = updated
            order.state = target
            order.updated_at = occurred_at

    def apply_order_update(self, order: ExchangeOrder, update: OrderUpdate) -> bool:
        candidate = _copy_update(update)
        with self._lock:
            current = self._require_current_order(order)
            if current.exchange_order_id != candidate.exchange_order_id:
                raise ExecutionOwnershipError("order_update_order_mismatch")
            seen = self._order_updates.get(candidate.identity)
            if seen is not None:
                if seen != candidate:
                    raise OrderVersionConflictError(
                        "order_update_identity_conflict_reconciliation_required"
                    )
                return False
            version_key = (candidate.exchange_order_id, candidate.exchange_version)
            payload = (candidate.state, candidate.cumulative_fill)
            known_payload = self._order_version_payloads.get(version_key)
            if known_payload is not None:
                if known_payload != payload:
                    raise OrderVersionConflictError(
                        "order_version_conflict_reconciliation_required"
                    )
                self._order_updates[candidate.identity] = candidate
                self._accepted_authoritative_event()
                if candidate.exchange_version < current.version:
                    self._record_order_version_regression(candidate)
                else:
                    self._observe_order_update_clock_skew(candidate, current.updated_at)
                return False
            if candidate.exchange_version < current.version:
                self._require_consistent_historical_order_payload(candidate)
                self._order_updates[candidate.identity] = candidate
                self._order_version_payloads[version_key] = payload
                self._accepted_authoritative_event()
                self._record_order_version_regression(candidate)
                return False
            if candidate.cumulative_fill < current.cumulative_fill:
                raise InvalidStateTransitionError("order_fill_regression")
            current_venue_state = _venue_state(current)
            if candidate.state is not current_venue_state:
                _transition(
                    current_venue_state,
                    candidate.state,
                    _VENUE_ORDER_TRANSITIONS,
                    "invalid_order_transition",
                )
            local_state = current.state
            if _local_tracks_venue(current.state, current_venue_state):
                local_state = _local_state_from_venue(candidate.state)
            skewed = candidate.occurred_at < current.updated_at
            updated = replace(
                current,
                state=local_state,
                version=candidate.exchange_version,
                cumulative_fill=candidate.cumulative_fill,
                updated_at=max(current.updated_at, candidate.occurred_at),
                venue_state=candidate.state,
            )
            self._orders[updated.exchange_order_id] = updated
            self._order_updates[candidate.identity] = candidate
            self._order_version_payloads[version_key] = payload
            self._accepted_authoritative_event()
            if skewed:
                self._observe_order_update_clock_skew(candidate, updated.updated_at)
            order.state = updated.state
            order.version = updated.version
            order.cumulative_fill = updated.cumulative_fill
            order.updated_at = updated.updated_at
            order.venue_state = updated.venue_state
            return True

    def apply_fill(self, fill: Fill) -> bool:
        candidate = _copy_fill(fill)
        with self._lock:
            existing = self._fills.get(candidate.identity)
            if existing is not None:
                if not _fills_are_field_equivalent(existing, candidate):
                    raise FillIdentityConflictError(
                        "fill_identity_conflict_reconciliation_required"
                    )
                return False
            owned_order, owned_leg = self._require_fill_ownership(candidate)
            try:
                new_filled_quantity = _exact_decimal_sum(
                    (self._filled_quantity, candidate.quantity)
                )
                new_leg_filled_quantity = _exact_decimal_sum(
                    (owned_leg.filled_quantity, candidate.quantity)
                )
            except DecimalException:
                raise ExecutionArithmeticError("fill_total_nonfinite") from None
            if not _execution_decimal_supported(
                new_filled_quantity
            ) or not _execution_decimal_supported(new_leg_filled_quantity):
                raise ExecutionArithmeticError("fill_total_out_of_range")
            self._fills[candidate.identity] = candidate
            self._filled_quantity = new_filled_quantity
            self._legs[owned_leg.leg_id] = replace(
                owned_leg,
                filled_quantity=new_leg_filled_quantity,
            )
            self._accepted_authoritative_event()
            self._apply_late_fill_safety(candidate, owned_order, owned_leg)
            if candidate.received_at < candidate.occurred_at:
                self._record_clock_skew(
                    "fill:" + ":".join(candidate.identity),
                    candidate.received_at,
                )
            return True

    def _validate_resume_evidence(
        self,
        evidence: ResumeEvidence | None,
        occurred_at: datetime,
    ) -> str:
        if evidence is None:
            raise ResumeEvidenceError("resume_evidence_required")
        candidate = _copy_resume_evidence(evidence)
        if candidate.intent_id != self._intent.intent_id:
            raise ResumeEvidenceError("resume_evidence_intent_mismatch")
        if candidate.paused_intent_version != self._intent.version:
            raise ResumeEvidenceError("resume_evidence_version_mismatch")
        if candidate.reconciled_at <= self._intent.updated_at:
            raise ResumeEvidenceError("resume_reconciliation_stale")
        if candidate.authoritative_revision != self._authoritative_revision:
            raise ResumeEvidenceError("resume_authoritative_revision_mismatch")
        if (
            self._paused_authoritative_revision is None
            or candidate.authoritative_revision <= self._paused_authoritative_revision
        ):
            raise ResumeEvidenceError("resume_reconciliation_revision_stale")
        watermark = self._reconciliations.get(candidate.reconciliation_id)
        if (
            watermark is None
            or watermark.authoritative_revision != candidate.authoritative_revision
            or watermark.occurred_at != candidate.reconciled_at
        ):
            raise ResumeEvidenceError("resume_reconciliation_watermark_mismatch")
        if candidate.approved_at > occurred_at:
            raise ResumeEvidenceError("resume_approval_not_yet_valid")
        if candidate.expires_at < occurred_at:
            raise ResumeEvidenceError("resume_approval_expired")
        if candidate.approval_id in self._used_resume_approval_ids:
            raise ResumeEvidenceError("resume_approval_already_consumed")
        return candidate.approval_id

    def _advance_authoritative_revision(self) -> int:
        self._authoritative_revision += 1
        return self._authoritative_revision

    def _accepted_authoritative_event(self) -> None:
        self._advance_authoritative_revision()

    def _require_consistent_historical_order_payload(self, update: OrderUpdate) -> None:
        history = {
            version: payload
            for (order_id, version), payload in self._order_version_payloads.items()
            if order_id == update.exchange_order_id
        }
        history[update.exchange_version] = (update.state, update.cumulative_fill)
        ordered_payloads = [payload for _, payload in sorted(history.items())]
        for index in range(1, len(ordered_payloads)):
            if not _venue_history_step_is_valid(
                ordered_payloads[index - 1],
                ordered_payloads[index],
            ):
                raise OrderVersionConflictError("order_history_conflict_reconciliation_required")

    def _observe_order_update_clock_skew(
        self,
        update: OrderUpdate,
        local_updated_at: datetime,
    ) -> None:
        if update.occurred_at < local_updated_at:
            self._record_clock_skew(
                f"order:{update.exchange_order_id}:{update.exchange_update_id}:"
                f"{update.exchange_version}",
                local_updated_at,
            )

    def _record_order_version_regression(self, update: OrderUpdate) -> None:
        self._record_clock_skew(
            f"{_ORDER_VERSION_REGRESSION}:{update.exchange_order_id}:"
            f"{update.exchange_update_id}:{update.exchange_version}",
            update.occurred_at,
        )

    def _record_clock_skew(self, event_id: str, observed_at: datetime) -> None:
        self._clock_skew_event_ids.add(event_id)
        if self._intent.state is not IntentState.LATCHED_CRITICAL:
            self._force_paused(observed_at)

    def _force_paused(self, observed_at: datetime) -> None:
        if self._intent.state is IntentState.PAUSED:
            return
        self._intent.state = IntentState.PAUSED
        self._intent.version += 1
        self._intent.updated_at = max(self._intent.updated_at, observed_at)
        self._paused_authoritative_revision = self._authoritative_revision

    def _require_current_leg(self, leg: OrderLeg) -> OrderLeg:
        candidate = _copy_leg(leg)
        current = self._legs.get(candidate.leg_id)
        if current is None:
            raise ExecutionOwnershipError("leg_not_registered")
        if (
            current.intent_id != candidate.intent_id
            or current.state is not candidate.state
            or current.requested_quantity != candidate.requested_quantity
            or current.updated_at != candidate.updated_at
        ):
            raise ExecutionOwnershipError("stale_leg_state")
        return current

    def _require_current_order(self, order: ExchangeOrder) -> ExchangeOrder:
        candidate = _copy_order(order)
        current = self._orders.get(candidate.exchange_order_id)
        if current is None:
            raise ExecutionOwnershipError("order_not_registered")
        if current != candidate:
            raise ExecutionOwnershipError("stale_order_state")
        return current

    def _require_fill_ownership(self, fill: Fill) -> tuple[ExchangeOrder, OrderLeg]:
        order = self._orders.get(fill.exchange_order_id)
        if order is None:
            raise ExecutionOwnershipError("fill_order_not_registered")
        leg = self._legs.get(fill.leg_id)
        if leg is None:
            raise ExecutionOwnershipError("fill_leg_not_registered")
        if fill.intent_id != self._intent.intent_id:
            raise ExecutionOwnershipError("fill_intent_mismatch")
        if order.intent_id != self._intent.intent_id or leg.intent_id != self._intent.intent_id:
            raise ExecutionOwnershipError("fill_intent_ownership_mismatch")
        if order.leg_id != leg.leg_id:
            raise ExecutionOwnershipError("order_leg_ownership_mismatch")
        return order, leg

    def _apply_late_fill_safety(
        self,
        fill: Fill,
        order: ExchangeOrder,
        leg: OrderLeg,
    ) -> None:
        target: IntentState | None = None
        if self._intent.state is IntentState.COMPLETED:
            target = IntentState.EXITING
        elif self._intent.state is IntentState.CANCELLED:
            target = IntentState.PAUSED
        elif self._intent.state is IntentState.FAILED:
            target = IntentState.LATCHED_CRITICAL
        elif self._intent.state is IntentState.LATCHED_CRITICAL:
            return
        elif (
            order.state in _LATE_ORDER_STATES or leg.state in _LATE_LEG_STATES
        ) and self._intent.state not in {IntentState.PAUSED, IntentState.EXITING}:
            target = IntentState.PAUSED
        if target is not None and target is not self._intent.state:
            self._intent.state = target
            self._intent.version += 1
            self._intent.updated_at = max(self._intent.updated_at, fill.received_at)
            self._paused_authoritative_revision = (
                self._authoritative_revision if target is IntentState.PAUSED else None
            )


def _validate_snapshot(snapshot: ExecutionSnapshot) -> ExecutionSnapshot:
    if not isinstance(snapshot, ExecutionSnapshot):
        raise CorruptSnapshotError("execution_snapshot_required")
    try:
        restored_intent = _copy_intent(snapshot.intent)
    except TypeError, ValueError:
        raise CorruptSnapshotError("snapshot_intent_invalid") from None
    if (
        not isinstance(snapshot.filled_quantity, Decimal)
        or not snapshot.filled_quantity.is_finite()
        or snapshot.filled_quantity < 0
        or not _execution_decimal_supported(snapshot.filled_quantity)
    ):
        raise CorruptSnapshotError("snapshot_filled_quantity_invalid")
    if (
        isinstance(snapshot.authoritative_revision, bool)
        or not isinstance(snapshot.authoritative_revision, int)
        or snapshot.authoritative_revision < 0
    ):
        raise CorruptSnapshotError("snapshot_authoritative_revision_invalid")
    if snapshot.paused_authoritative_revision is not None and (
        isinstance(snapshot.paused_authoritative_revision, bool)
        or not isinstance(snapshot.paused_authoritative_revision, int)
        or snapshot.paused_authoritative_revision < 0
        or snapshot.paused_authoritative_revision > snapshot.authoritative_revision
    ):
        raise CorruptSnapshotError("snapshot_paused_revision_invalid")
    if restored_intent.state is IntentState.PAUSED:
        if snapshot.paused_authoritative_revision is None:
            raise CorruptSnapshotError("snapshot_paused_revision_invalid")
    elif snapshot.paused_authoritative_revision is not None:
        raise CorruptSnapshotError("snapshot_paused_revision_invalid")
    if not isinstance(snapshot.used_resume_approval_ids, frozenset) or any(
        not isinstance(value, str) or not value or value != value.strip()
        for value in snapshot.used_resume_approval_ids
    ):
        raise CorruptSnapshotError("snapshot_resume_approval_invalid")
    if not isinstance(snapshot.clock_skew_event_ids, frozenset) or any(
        not isinstance(value, str) or not value or value != value.strip()
        for value in snapshot.clock_skew_event_ids
    ):
        raise CorruptSnapshotError("snapshot_clock_skew_event_invalid")

    restored_reconciliations: list[ReconciliationWatermark] = []
    reconciliation_ids: set[str] = set()
    reconciliation_revisions: set[int] = set()
    for raw_watermark in snapshot.reconciliations:
        try:
            watermark = _copy_reconciliation_watermark(raw_watermark)
        except TypeError, ValueError:
            raise CorruptSnapshotError("snapshot_reconciliation_invalid") from None
        if (
            watermark.reconciliation_id in reconciliation_ids
            or watermark.authoritative_revision in reconciliation_revisions
            or watermark.authoritative_revision == 0
            or watermark.authoritative_revision > snapshot.authoritative_revision
        ):
            raise CorruptSnapshotError("snapshot_reconciliation_invalid")
        reconciliation_ids.add(watermark.reconciliation_id)
        reconciliation_revisions.add(watermark.authoritative_revision)
        restored_reconciliations.append(watermark)

    restored_legs: list[OrderLeg] = []
    leg_by_id: dict[str, OrderLeg] = {}
    for raw_leg in snapshot.legs:
        try:
            restored_leg = _copy_leg(raw_leg)
        except TypeError, ValueError:
            raise CorruptSnapshotError("snapshot_leg_invalid") from None
        if restored_leg.leg_id in leg_by_id:
            raise CorruptSnapshotError("snapshot_duplicate_leg")
        if restored_leg.intent_id != restored_intent.intent_id:
            raise CorruptSnapshotError("snapshot_leg_intent_mismatch")
        restored_legs.append(restored_leg)
        leg_by_id[restored_leg.leg_id] = restored_leg

    restored_orders: list[ExchangeOrder] = []
    order_by_id: dict[str, ExchangeOrder] = {}
    for raw_order in snapshot.orders:
        try:
            restored_order = _copy_order(raw_order)
        except TypeError, ValueError:
            raise CorruptSnapshotError("snapshot_order_invalid") from None
        if restored_order.exchange_order_id in order_by_id:
            raise CorruptSnapshotError("snapshot_duplicate_order")
        if restored_order.intent_id != restored_intent.intent_id:
            raise CorruptSnapshotError("snapshot_order_intent_mismatch")
        owned_leg = leg_by_id.get(restored_order.leg_id)
        if owned_leg is None or owned_leg.intent_id != restored_order.intent_id:
            raise CorruptSnapshotError("snapshot_order_leg_mismatch")
        restored_orders.append(restored_order)
        order_by_id[restored_order.exchange_order_id] = restored_order

    restored_fills: list[Fill] = []
    fill_identities: set[tuple[str, str, str]] = set()
    filled_by_leg = {leg_id: Decimal(0) for leg_id in leg_by_id}
    for raw_fill in snapshot.fills:
        try:
            restored_fill = _copy_fill(raw_fill)
        except TypeError, ValueError:
            raise CorruptSnapshotError("snapshot_fill_invalid") from None
        if restored_fill.identity in fill_identities:
            raise CorruptSnapshotError("snapshot_duplicate_fill")
        owned_order = order_by_id.get(restored_fill.exchange_order_id)
        owned_leg = leg_by_id.get(restored_fill.leg_id)
        if (
            owned_order is None
            or owned_leg is None
            or restored_fill.intent_id != restored_intent.intent_id
            or owned_order.intent_id != restored_fill.intent_id
            or owned_leg.intent_id != restored_fill.intent_id
            or owned_order.leg_id != restored_fill.leg_id
        ):
            raise CorruptSnapshotError("snapshot_fill_ownership_mismatch")
        fill_identities.add(restored_fill.identity)
        restored_fills.append(restored_fill)
        try:
            leg_total = _exact_decimal_sum(
                (filled_by_leg[restored_fill.leg_id], restored_fill.quantity)
            )
        except DecimalException:
            raise CorruptSnapshotError("snapshot_filled_quantity_invalid") from None
        if not _execution_decimal_supported(leg_total):
            raise CorruptSnapshotError("snapshot_filled_quantity_invalid")
        filled_by_leg[restored_fill.leg_id] = leg_total

    try:
        filled_sum = _exact_decimal_sum(fill.quantity for fill in restored_fills)
    except DecimalException:
        raise CorruptSnapshotError("snapshot_filled_quantity_invalid") from None
    if not _execution_decimal_supported(filled_sum):
        raise CorruptSnapshotError("snapshot_filled_quantity_invalid")
    if filled_sum != snapshot.filled_quantity:
        raise CorruptSnapshotError("snapshot_filled_sum_mismatch")
    if any(leg.filled_quantity != filled_by_leg[leg.leg_id] for leg in restored_legs):
        raise CorruptSnapshotError("snapshot_leg_filled_sum_mismatch")

    restored_updates: list[OrderUpdate] = []
    update_identities: set[tuple[str, str, int]] = set()
    version_payloads: dict[tuple[str, int], tuple[VenueOrderState, Decimal]] = {
        (order.exchange_order_id, order.version): (
            _venue_state(order),
            order.cumulative_fill,
        )
        for order in restored_orders
    }
    history_by_order: dict[str, dict[int, tuple[VenueOrderState, Decimal]]] = {
        order.exchange_order_id: {order.version: (_venue_state(order), order.cumulative_fill)}
        for order in restored_orders
    }
    for raw_update in snapshot.order_updates:
        try:
            restored_update = _copy_update(raw_update)
        except TypeError, ValueError:
            raise CorruptSnapshotError("snapshot_order_update_invalid") from None
        if restored_update.identity in update_identities:
            raise CorruptSnapshotError("snapshot_duplicate_order_update")
        owned_order = order_by_id.get(restored_update.exchange_order_id)
        if owned_order is None or restored_update.exchange_version > owned_order.version:
            raise CorruptSnapshotError("snapshot_order_update_version_invalid")
        version_key = (restored_update.exchange_order_id, restored_update.exchange_version)
        payload = (restored_update.state, restored_update.cumulative_fill)
        known_payload = version_payloads.get(version_key)
        if known_payload is not None and known_payload != payload:
            raise CorruptSnapshotError("snapshot_order_version_conflict")
        version_payloads[version_key] = payload
        history_by_order[restored_update.exchange_order_id][restored_update.exchange_version] = (
            payload
        )
        update_identities.add(restored_update.identity)
        restored_updates.append(restored_update)

    for history in history_by_order.values():
        previous_payload: tuple[VenueOrderState, Decimal] | None = None
        for _, payload in sorted(history.items()):
            if previous_payload is not None and not _venue_history_step_is_valid(
                previous_payload,
                payload,
            ):
                raise CorruptSnapshotError("snapshot_order_history_invalid")
            previous_payload = payload

    accepted_authoritative_events = (
        len(restored_fills) + len(restored_updates) + len(restored_reconciliations)
    )
    if snapshot.authoritative_revision != accepted_authoritative_events:
        raise CorruptSnapshotError("snapshot_authoritative_revision_inconsistent")

    return ExecutionSnapshot(
        intent=restored_intent,
        legs=tuple(restored_legs),
        orders=tuple(restored_orders),
        fills=tuple(restored_fills),
        order_updates=tuple(restored_updates),
        reconciliations=tuple(restored_reconciliations),
        used_resume_approval_ids=frozenset(snapshot.used_resume_approval_ids),
        clock_skew_event_ids=frozenset(snapshot.clock_skew_event_ids),
        authoritative_revision=snapshot.authoritative_revision,
        paused_authoritative_revision=snapshot.paused_authoritative_revision,
        filled_quantity=snapshot.filled_quantity,
    )


def _copy_intent(value: OrderIntent) -> OrderIntent:
    if not isinstance(value, OrderIntent):
        raise TypeError("order_intent_required")
    return OrderIntent(
        intent_id=value.intent_id,
        correlation_id=value.correlation_id,
        state=value.state,
        version=value.version,
        updated_at=value.updated_at,
    )


def _copy_leg(value: OrderLeg) -> OrderLeg:
    if not isinstance(value, OrderLeg):
        raise TypeError("order_leg_required")
    return OrderLeg(
        leg_id=value.leg_id,
        intent_id=value.intent_id,
        state=value.state,
        requested_quantity=value.requested_quantity,
        filled_quantity=value.filled_quantity,
        updated_at=value.updated_at,
    )


def _copy_order(value: ExchangeOrder) -> ExchangeOrder:
    if not isinstance(value, ExchangeOrder):
        raise TypeError("exchange_order_required")
    return ExchangeOrder(
        exchange_order_id=value.exchange_order_id,
        intent_id=value.intent_id,
        leg_id=value.leg_id,
        state=value.state,
        version=value.version,
        cumulative_fill=value.cumulative_fill,
        updated_at=value.updated_at,
        venue_state=value.venue_state,
    )


def _copy_fill(value: Fill) -> Fill:
    if not isinstance(value, Fill):
        raise TypeError("fill_required")
    return Fill(
        environment=value.environment,
        hashed_account=value.hashed_account,
        gate_trade_id=value.gate_trade_id,
        exchange_order_id=value.exchange_order_id,
        intent_id=value.intent_id,
        leg_id=value.leg_id,
        state=value.state,
        quantity=value.quantity,
        price=value.price,
        occurred_at=value.occurred_at,
        received_at=value.received_at,
    )


def _copy_update(value: OrderUpdate) -> OrderUpdate:
    if not isinstance(value, OrderUpdate):
        raise TypeError("order_update_required")
    return OrderUpdate(
        exchange_order_id=value.exchange_order_id,
        exchange_update_id=value.exchange_update_id,
        exchange_version=value.exchange_version,
        state=value.state,
        cumulative_fill=value.cumulative_fill,
        occurred_at=value.occurred_at,
    )


def _copy_resume_evidence(value: ResumeEvidence) -> ResumeEvidence:
    if not isinstance(value, ResumeEvidence):
        raise ResumeEvidenceError("resume_evidence_required")
    return ResumeEvidence(
        reconciliation_id=value.reconciliation_id,
        approval_id=value.approval_id,
        intent_id=value.intent_id,
        paused_intent_version=value.paused_intent_version,
        authoritative_revision=value.authoritative_revision,
        reconciled_at=value.reconciled_at,
        approved_at=value.approved_at,
        expires_at=value.expires_at,
    )


def _copy_reconciliation_watermark(
    value: ReconciliationWatermark,
) -> ReconciliationWatermark:
    if not isinstance(value, ReconciliationWatermark):
        raise TypeError("reconciliation_watermark_required")
    return ReconciliationWatermark(
        reconciliation_id=value.reconciliation_id,
        authoritative_revision=value.authoritative_revision,
        occurred_at=value.occurred_at,
    )


def _venue_state(order: ExchangeOrder) -> VenueOrderState:
    if order.venue_state is None:
        raise ValueError("venue_order_state_required")
    return order.venue_state


def _local_tracks_venue(
    local_state: ExchangeOrderState,
    venue_state: VenueOrderState,
) -> bool:
    return {
        ExchangeOrderState.CREATED: VenueOrderState.UNKNOWN,
        ExchangeOrderState.SUBMITTING: VenueOrderState.UNKNOWN,
        ExchangeOrderState.UNKNOWN_IN_FLIGHT: VenueOrderState.UNKNOWN,
        ExchangeOrderState.RECONCILING: VenueOrderState.UNKNOWN,
        ExchangeOrderState.WORKING: VenueOrderState.WORKING,
        ExchangeOrderState.PARTIALLY_FILLED: VenueOrderState.PARTIALLY_FILLED,
        ExchangeOrderState.FILLED: VenueOrderState.FILLED,
        ExchangeOrderState.CANCELLED: VenueOrderState.CANCELLED,
        ExchangeOrderState.FAILED: VenueOrderState.FAILED,
    }.get(local_state) is venue_state


def _local_state_from_venue(state: VenueOrderState) -> ExchangeOrderState:
    return {
        VenueOrderState.UNKNOWN: ExchangeOrderState.RECONCILING,
        VenueOrderState.WORKING: ExchangeOrderState.WORKING,
        VenueOrderState.PARTIALLY_FILLED: ExchangeOrderState.PARTIALLY_FILLED,
        VenueOrderState.FILLED: ExchangeOrderState.FILLED,
        VenueOrderState.CANCELLED: ExchangeOrderState.CANCELLED,
        VenueOrderState.FAILED: ExchangeOrderState.FAILED,
    }[state]


def _fills_are_field_equivalent(first: Fill, second: Fill) -> bool:
    return (
        first.environment == second.environment
        and first.hashed_account == second.hashed_account
        and first.gate_trade_id == second.gate_trade_id
        and first.exchange_order_id == second.exchange_order_id
        and first.intent_id == second.intent_id
        and first.leg_id == second.leg_id
        and first.state is second.state
        and first.quantity.as_tuple() == second.quantity.as_tuple()
        and first.price.as_tuple() == second.price.as_tuple()
        and first.occurred_at == second.occurred_at
        and first.received_at == second.received_at
    )


def _venue_history_step_is_valid(
    previous: tuple[VenueOrderState, Decimal],
    current: tuple[VenueOrderState, Decimal],
) -> bool:
    previous_state, previous_fill = previous
    state, cumulative_fill = current
    return cumulative_fill >= previous_fill and (
        state is previous_state or state in _VENUE_ORDER_TRANSITIONS[previous_state]
    )


def _exact_decimal_sum(values: Iterable[Decimal]) -> Decimal:
    with localcontext(_EXECUTION_DECIMAL_CONTEXT):
        total = Decimal(0)
        for value in values:
            total += _canonical_decimal(value)
        return total


def _canonical_decimal(value: Decimal) -> Decimal:
    if value.is_zero():
        return Decimal(0)
    parts = value.as_tuple()
    significant_end = len(parts.digits)
    while significant_end > 0 and parts.digits[significant_end - 1] == 0:
        significant_end -= 1
    trailing_zeros = len(parts.digits) - significant_end
    return Decimal(
        (
            parts.sign,
            parts.digits[:significant_end],
            int(parts.exponent) + trailing_zeros,
        )
    )


def _execution_decimal_supported(value: Decimal) -> bool:
    return (
        value.is_finite()
        and (value.is_zero() or abs(value.adjusted()) <= _MAX_INPUT_ADJUSTED_EXPONENT)
        and _significant_digit_count(value) <= _MAX_INPUT_SIGNIFICANT_DIGITS
    )


def _significant_digit_count(value: Decimal) -> int:
    if value.is_zero():
        return 0
    digits = value.as_tuple().digits
    significant_end = len(digits)
    while significant_end > 0 and digits[significant_end - 1] == 0:
        significant_end -= 1
    return significant_end


def _require_timestamp_not_before(value: datetime, minimum: datetime) -> None:
    if value < minimum:
        raise InvalidStateTransitionError("timestamp_regression")


def _require_ids(*values: str) -> None:
    if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
        raise ValueError("nonempty_id_required")


def _require_nonnegative_int(value: int, message: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(message)


def _require_nonnegative_decimal(value: Decimal, message: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(message)
    if not value.is_zero() and abs(value.adjusted()) > _MAX_INPUT_ADJUSTED_EXPONENT:
        raise ValueError("decimal_magnitude_out_of_range")
    if _significant_digit_count(value) > _MAX_INPUT_SIGNIFICANT_DIGITS:
        raise ValueError("decimal_precision_out_of_range")


def _transition[S](
    current: S,
    target: S,
    transitions: dict[S, frozenset[S]],
    message: str,
) -> None:
    if type(target) is not type(current) or target not in transitions.get(current, frozenset()):
        raise InvalidStateTransitionError(message)
