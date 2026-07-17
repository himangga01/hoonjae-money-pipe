"""Monotonic stop protection generations and fenced exit attempts."""

from dataclasses import dataclass
from decimal import Decimal
from threading import RLock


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
