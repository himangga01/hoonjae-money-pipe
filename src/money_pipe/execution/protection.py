"""Monotonic stop protection generations and fenced exit attempts."""

from dataclasses import dataclass
from decimal import Decimal
from threading import RLock

from money_pipe.domain.enums import VenueQuantityUnit


class ProtectionError(ValueError):
    """Secret-safe protection invariant violation."""


class ConcurrentCloseError(ProtectionError):
    """A protection generation already owns an open fenced close."""


@dataclass(frozen=True, slots=True)
class ExitAttempt:
    """Unique `(intent, generation, sequence)` close request."""

    intent_id: str
    generation: int
    sequence: int
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class ProtectionSnapshot:
    """Durable protection state used as the planner's sole prior-state input."""

    intent_id: str
    generation: int
    protected_quantity: Decimal
    next_exit_sequence: int
    active_stop_exchange_order_id: str | None
    pending_stop_exchange_order_id: str | None
    latched_critical: bool

    def __post_init__(self) -> None:
        if (
            not isinstance(self.intent_id, str)
            or not self.intent_id
            or self.intent_id != self.intent_id.strip()
        ):
            raise ProtectionError("intent_id_required")
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation <= 0
        ):
            raise ProtectionError("positive_protection_generation_required")
        _require_nonnegative(
            self.protected_quantity,
            "nonnegative_protected_quantity_required",
        )
        if (
            isinstance(self.next_exit_sequence, bool)
            or not isinstance(self.next_exit_sequence, int)
            or self.next_exit_sequence < 0
        ):
            raise ProtectionError("nonnegative_exit_sequence_required")
        for value in (
            self.active_stop_exchange_order_id,
            self.pending_stop_exchange_order_id,
        ):
            if value is not None and (
                not isinstance(value, str) or not value or value != value.strip()
            ):
                raise ProtectionError("canonical_stop_order_identity_required")
        if not isinstance(self.latched_critical, bool):
            raise ProtectionError("boolean_critical_latch_required")


@dataclass(frozen=True, slots=True)
class ProtectionPlan:
    """Desired protection for the latest authoritative owned quantity."""

    generation: int
    desired_quantity: Decimal
    target_quantities: tuple[Decimal, ...]
    quantity_unit: VenueQuantityUnit
    reduce_only: bool
    create_before_cancel: bool

    def __post_init__(self) -> None:
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation <= 0
        ):
            raise ProtectionError("positive_protection_generation_required")
        _require_positive(
            self.desired_quantity,
            "positive_protected_quantity_required",
        )
        if (
            not isinstance(self.target_quantities, tuple)
            or not self.target_quantities
            or any(
                not _supported_decimal(quantity, max_significant_digits=32)
                or quantity <= 0
                for quantity in self.target_quantities
            )
            or _sum_exact(self.target_quantities) != self.desired_quantity
        ):
            raise ProtectionError("valid_target_allocation_required")
        if not isinstance(self.quantity_unit, VenueQuantityUnit):
            raise ProtectionError("venue_quantity_unit_required")
        if self.reduce_only is not (
            self.quantity_unit is VenueQuantityUnit.CONTRACT
        ):
            raise ProtectionError("quantity_unit_reduce_only_mismatch")
        if not isinstance(self.create_before_cancel, bool):
            raise ProtectionError("boolean_replace_order_required")


class ProtectionCoordinator:
    """Reference state machine for one intent's stop-to-zero loop."""

    def __init__(self, intent_id: str) -> None:
        if not isinstance(intent_id, str) or not intent_id or intent_id != intent_id.strip():
            raise ProtectionError("intent_id_required")
        self._intent_id = intent_id
        self._generation = 0
        self._next_sequence = 0
        self._protected_quantity = Decimal(0)
        self._open: ExitAttempt | None = None
        self._latched_critical = False
        self._last_residue = Decimal(0)
        self._lock = RLock()

    def install(self, protected_quantity: Decimal) -> int:
        """Install a strictly newer protection owner without reversing generation."""
        _require_positive(protected_quantity, "positive_protected_quantity_required")
        with self._lock:
            if self._latched_critical:
                raise ProtectionError("critical_latch_active")
            if self._open is not None:
                raise ConcurrentCloseError("open_fenced_close")
            self._generation += 1
            self._next_sequence = 0
            self._protected_quantity = protected_quantity
            return self._generation

    def plan_owned_quantity(
        self,
        current: ProtectionSnapshot | None,
        *,
        intent_id: str,
        authoritative_owned: Decimal,
        target_count: int,
        quantity_quantum: Decimal,
        quantity_unit: VenueQuantityUnit,
    ) -> ProtectionPlan:
        """Plan protection without mutating process-local state.

        The first positive ownership creates generation one. Later fills resize the
        same durable generation, and an active stop is never replaced by cancelling
        it before the new stop has authoritative WORKING evidence.
        """
        if (
            not isinstance(intent_id, str)
            or not intent_id
            or intent_id != intent_id.strip()
            or intent_id != self._intent_id
        ):
            raise ProtectionError("intent_id_required")
        _require_positive(
            authoritative_owned,
            "positive_owned_quantity_required",
        )
        if (
            isinstance(target_count, bool)
            or not isinstance(target_count, int)
            or target_count <= 0
            or not _supported_decimal(quantity_quantum, max_significant_digits=32)
            or quantity_quantum <= 0
            or not isinstance(quantity_unit, VenueQuantityUnit)
        ):
            raise ProtectionError("valid_protection_plan_required")
        if current is not None:
            if not isinstance(current, ProtectionSnapshot):
                raise ProtectionError("protection_snapshot_required")
            if current.intent_id != intent_id:
                raise ProtectionError("protection_intent_mismatch")
            if current.latched_critical:
                raise ProtectionError("critical_latch_active")
            if current.pending_stop_exchange_order_id is not None:
                raise ProtectionError("pending_stop_reconciliation_required")
            generation = current.generation
            replacing = (
                current.active_stop_exchange_order_id is not None
                and current.protected_quantity != authoritative_owned
            )
        else:
            generation = 1
            replacing = False
        targets = _allocate_targets(
            authoritative_owned,
            target_count,
            quantity_quantum,
        )
        return ProtectionPlan(
            generation=generation,
            desired_quantity=authoritative_owned,
            target_quantities=targets,
            quantity_unit=quantity_unit,
            reduce_only=quantity_unit is VenueQuantityUnit.CONTRACT,
            create_before_cancel=replacing,
        )

    def next_exit(self, authoritative_owned: Decimal) -> ExitAttempt:
        """Open at most one close, capped so it cannot create reverse exposure."""
        _require_positive(authoritative_owned, "positive_owned_quantity_required")
        with self._lock:
            if self._generation == 0:
                raise ProtectionError("protection_generation_required")
            if self._open is not None:
                raise ConcurrentCloseError("open_fenced_close")
            quantity = min(self._protected_quantity, authoritative_owned)
            _require_positive(quantity, "positive_exit_quantity_required")
            attempt = ExitAttempt(
                self._intent_id,
                self._generation,
                self._next_sequence,
                quantity,
            )
            self._next_sequence += 1
            self._open = attempt
            return attempt

    def complete(self, attempt: ExitAttempt, filled_quantity: Decimal) -> None:
        """Close an attempt and retain any residual protection in the same generation."""
        _require_nonnegative(filled_quantity, "nonnegative_exit_fill_required")
        with self._lock:
            self._require_open(attempt)
            if filled_quantity > attempt.quantity:
                raise ProtectionError("exit_fill_exceeds_request")
            self._protected_quantity = max(
                Decimal(0),
                _exact_quantity_add(self._protected_quantity, -filled_quantity),
            )
            self._last_residue = self._protected_quantity
            self._open = None

    def note_late_fill(self, quantity: Decimal) -> None:
        """Attach a late entry fill to the current generation; only sequence advances."""
        _require_positive(quantity, "positive_late_fill_required")
        with self._lock:
            if self._generation == 0:
                raise ProtectionError("protection_generation_required")
            self._protected_quantity = _exact_quantity_add(self._protected_quantity, quantity)
            self._last_residue = self._protected_quantity

    def venue_unavailable(self, attempt: ExitAttempt, residue: Decimal) -> None:
        """Latch critical while retaining the protection owner and unknown close."""
        _require_positive(residue, "positive_residue_required")
        with self._lock:
            self._require_open(attempt)
            self._latched_critical = True
            self._last_residue = residue

    def reconcile_after_recovery(self, attempt: ExitAttempt, authoritative_owned: Decimal) -> None:
        """Resolve the unknown attempt from authority before permitting the next sequence."""
        _require_nonnegative(authoritative_owned, "nonnegative_owned_quantity_required")
        with self._lock:
            self._require_open(attempt)
            self._protected_quantity = authoritative_owned
            self._last_residue = authoritative_owned
            self._open = None

    @property
    def latched_critical(self) -> bool:
        with self._lock:
            return self._latched_critical

    def residue_report(self) -> Decimal:
        """Repeat the authoritative residue while critical remains latched."""
        with self._lock:
            return self._last_residue

    def _require_open(self, attempt: ExitAttempt) -> None:
        if self._open != attempt:
            raise ProtectionError("current_exit_attempt_required")


def _require_positive(value: Decimal, code: str) -> None:
    if not _supported_decimal(value, max_significant_digits=32) or value <= 0:
        raise ProtectionError(code)


def _require_nonnegative(value: Decimal, code: str) -> None:
    if not _supported_decimal(value, max_significant_digits=32) or value < 0:
        raise ProtectionError(code)


def _exact_quantity_add(left: Decimal, right: Decimal) -> Decimal:
    """Add finite base-10 quantities without inheriting the caller Decimal context."""
    left_coefficient, left_exponent = _signed_coefficient(left)
    right_coefficient, right_exponent = _signed_coefficient(right)
    common_exponent = min(left_exponent, right_exponent)
    coefficient = left_coefficient * 10 ** (left_exponent - common_exponent)
    coefficient += right_coefficient * 10 ** (right_exponent - common_exponent)
    result = _decimal_from_coefficient(coefficient, common_exponent)
    if not _supported_decimal(result, max_significant_digits=80):
        raise ProtectionError("quantity_calculation_out_of_range")
    return result


def _supported_decimal(value: object, *, max_significant_digits: int) -> bool:
    if not isinstance(value, Decimal) or not value.is_finite():
        return False
    if not value.is_zero() and abs(value.adjusted()) > 10_000:
        return False
    digits = value.as_tuple().digits
    significant_end = len(digits)
    while significant_end > 0 and digits[significant_end - 1] == 0:
        significant_end -= 1
    return significant_end <= max_significant_digits


def _signed_coefficient(value: Decimal) -> tuple[int, int]:
    parts = value.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int):  # finite values always carry an integer exponent
        raise ProtectionError("quantity_calculation_out_of_range")
    coefficient = 0
    for digit in parts.digits:
        coefficient = coefficient * 10 + digit
    return (-coefficient if parts.sign else coefficient), exponent


def _decimal_from_coefficient(coefficient: int, exponent: int) -> Decimal:
    if coefficient == 0:
        return Decimal(0)
    sign = int(coefficient < 0)
    absolute = abs(coefficient)
    while absolute % 10 == 0:
        absolute //= 10
        exponent += 1
    if absolute.bit_length() > 272:  # safely above the 80-decimal-digit aggregate bound
        raise ProtectionError("quantity_calculation_out_of_range")
    digits = tuple(int(character) for character in str(absolute))
    return Decimal((sign, digits, exponent))


def _allocate_targets(
    actual_owned: Decimal,
    target_count: int,
    quantity_quantum: Decimal,
) -> tuple[Decimal, ...]:
    quotient = actual_owned / quantity_quantum
    integral = quotient.to_integral_value()
    if quotient != integral:
        raise ProtectionError("valid_target_allocation_required")
    units = int(integral)
    effective_target_count = min(target_count, units)
    per_target = units // effective_target_count
    final_target = units - per_target * (effective_target_count - 1)
    ordinary = _exact_quantity_add(
        Decimal(0),
        quantity_quantum * per_target,
    )
    final = _exact_quantity_add(
        Decimal(0),
        quantity_quantum * final_target,
    )
    return (ordinary,) * (effective_target_count - 1) + (final,)


def _sum_exact(values: tuple[Decimal, ...]) -> Decimal:
    total = Decimal(0)
    for value in values:
        total = _exact_quantity_add(total, value)
    return total
