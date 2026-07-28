"""Fill-derived target allocation and intent-owned quantity accounting."""

from decimal import Decimal
from threading import RLock

from money_pipe.execution.protection import (
    ProtectionError,
    _exact_quantity_add,
    _supported_decimal,
)
from money_pipe.execution.gate_result import GateCostKind


def allocate_targets(
    actual_filled: Decimal,
    target_count: int,
    quantity_quantum: Decimal,
) -> tuple[Decimal, ...]:
    """Allocate actual fills equally; the final target absorbs quantized residue."""
    if (
        not _positive(actual_filled)
        or isinstance(target_count, bool)
        or not isinstance(target_count, int)
        or target_count <= 0
        or not _positive(quantity_quantum)
    ):
        raise ProtectionError("valid_target_allocation_required")
    units = _integer_multiple(actual_filled, quantity_quantum)
    if units is None:
        raise ProtectionError("valid_target_allocation_required")
    per_target_units = units // target_count
    if per_target_units <= 0:
        raise ProtectionError("target_allocation_dust")
    final_target_units = units - per_target_units * (target_count - 1)
    ordinary = _quantity_from_units(per_target_units, quantity_quantum)
    final = _quantity_from_units(final_target_units, quantity_quantum)
    return (ordinary,) * (target_count - 1) + (final,)


class OwnedLedger:
    """Deduplicated base ownership ledger; quote/third-token fees remain cost only."""

    def __init__(self, base_asset: str) -> None:
        if not isinstance(base_asset, str) or not base_asset.strip():
            raise ProtectionError("base_asset_required")
        self._base_asset = base_asset.strip().upper()
        self._fills: dict[str, tuple[Decimal, Decimal, str | None, Decimal, str | None]] = {}
        self._costs: dict[str, tuple[GateCostKind, Decimal, str]] = {}
        self._exits: dict[str, Decimal] = {}
        self._base_fills = Decimal(0)
        self._base_fees = Decimal(0)
        self._base_rebates = Decimal(0)
        self._exit_quantity = Decimal(0)
        self._lock = RLock()

    def record_fill(
        self,
        trade_id: str,
        quantity: Decimal,
        *,
        fee: Decimal = Decimal(0),
        fee_currency: str | None = None,
        rebate: Decimal = Decimal(0),
        rebate_currency: str | None = None,
    ) -> bool:
        """Apply one unique fill and its base-denominated fee/rebate exactly once."""
        if (
            not _valid_identity(trade_id)
            or not _positive(quantity)
            or not _nonnegative(fee)
            or not _nonnegative(rebate)
        ):
            raise ProtectionError("valid_fill_required")
        normalized_fee_currency = _normalize_currency(
            fee_currency,
            required=fee > 0,
            code="fee_currency_required",
        )
        normalized_rebate_currency = _normalize_currency(
            rebate_currency,
            required=rebate > 0,
            code="rebate_currency_required",
        )
        fingerprint = (
            quantity,
            fee,
            normalized_fee_currency,
            rebate,
            normalized_rebate_currency,
        )
        with self._lock:
            previous = self._fills.get(trade_id)
            if previous is not None:
                if previous != fingerprint:
                    raise ProtectionError("conflicting_fill_identity")
                return False
            next_base_fills = _exact_quantity_add(self._base_fills, quantity)
            next_base_fees = self._base_fees
            next_base_rebates = self._base_rebates
            if normalized_fee_currency == self._base_asset:
                next_base_fees = _exact_quantity_add(next_base_fees, fee)
            if normalized_rebate_currency == self._base_asset:
                next_base_rebates = _exact_quantity_add(next_base_rebates, rebate)
            self._fills[trade_id] = fingerprint
            self._base_fills = next_base_fills
            self._base_fees = next_base_fees
            self._base_rebates = next_base_rebates
            return True

    def record_cost(
        self,
        source_ref: str,
        *,
        kind: GateCostKind,
        amount: Decimal,
        currency: str,
    ) -> bool:
        """Apply one source-bound fee or rebate without netting currencies."""
        if (
            not _valid_identity(source_ref)
            or not isinstance(kind, GateCostKind)
            or not _positive(amount)
        ):
            raise ProtectionError("valid_cost_required")
        normalized_currency = _normalize_currency(
            currency,
            required=True,
            code="cost_currency_required",
        )
        if normalized_currency is None:
            raise ProtectionError("cost_currency_required")
        fingerprint = (kind, amount, normalized_currency)
        with self._lock:
            previous = self._costs.get(source_ref)
            if previous is not None:
                if previous != fingerprint:
                    raise ProtectionError("conflicting_cost_identity")
                return False
            next_base_fees = self._base_fees
            next_base_rebates = self._base_rebates
            if normalized_currency == self._base_asset:
                if kind is GateCostKind.FEE:
                    next_base_fees = _exact_quantity_add(next_base_fees, amount)
                else:
                    next_base_rebates = _exact_quantity_add(next_base_rebates, amount)
            self._costs[source_ref] = fingerprint
            self._base_fees = next_base_fees
            self._base_rebates = next_base_rebates
            return True

    def record_order_rebate(
        self,
        order_id: str,
        amount: Decimal,
        currency: str,
    ) -> bool:
        """Apply an order-level rebate exactly once under its venue order identity."""
        if not _valid_identity(order_id):
            raise ProtectionError("valid_order_rebate_required")
        return self.record_cost(
            f"order:{order_id}:rebated_fee",
            kind=GateCostKind.REBATE,
            amount=amount,
            currency=currency,
        )

    def record_exit(
        self,
        exit_id: str,
        quantity: Decimal,
        *,
        authoritative_free_locked: Decimal,
    ) -> bool:
        """Apply one unique exit only within ledger and authoritative ownership."""
        if (
            not _valid_identity(exit_id)
            or not _positive(quantity)
            or not _nonnegative(authoritative_free_locked)
        ):
            raise ProtectionError("valid_exit_required")
        with self._lock:
            previous = self._exits.get(exit_id)
            if previous is not None:
                if previous != quantity:
                    raise ProtectionError("conflicting_exit_identity")
                return False
            if quantity > min(self.ledger_owned, authoritative_free_locked):
                raise ProtectionError("exit_exceeds_owned_cap")
            next_exit_quantity = _exact_quantity_add(self._exit_quantity, quantity)
            self._exits[exit_id] = quantity
            self._exit_quantity = next_exit_quantity
            return True

    @property
    def ledger_owned(self) -> Decimal:
        """Return nonnegative ownership from deduplicated fills, fees, rebates, and exits."""
        with self._lock:
            value = _exact_quantity_add(self._base_fills, -self._base_fees)
            value = _exact_quantity_add(value, self._base_rebates)
            value = _exact_quantity_add(value, -self._exit_quantity)
            return max(Decimal(0), value)

    def exit_cap(self, authoritative_free_locked: Decimal) -> Decimal:
        """Cap exits at the smaller of ledger ownership and authoritative attributable balance."""
        if not _nonnegative(authoritative_free_locked):
            raise ProtectionError("valid_authoritative_balance_required")
        return min(self.ledger_owned, authoritative_free_locked)


def _positive(value: Decimal) -> bool:
    return _supported_decimal(value, max_significant_digits=32) and value > 0


def _nonnegative(value: Decimal) -> bool:
    return _supported_decimal(value, max_significant_digits=32) and value >= 0


def _normalize_currency(value: str | None, *, required: bool, code: str) -> str | None:
    if value is None:
        if required:
            raise ProtectionError(code)
        return None
    if not isinstance(value, str) or not value.strip():
        raise ProtectionError(code)
    return value.strip().upper()


def _valid_identity(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _integer_multiple(value: Decimal, quantum: Decimal) -> int | None:
    value_coefficient, value_exponent = _unsigned_coefficient(value)
    quantum_coefficient, quantum_exponent = _unsigned_coefficient(quantum)
    exponent_delta = value_exponent - quantum_exponent
    if exponent_delta >= 0:
        numerator = value_coefficient * 10**exponent_delta
        denominator = quantum_coefficient
    else:
        numerator = value_coefficient
        denominator = quantum_coefficient * 10 ** (-exponent_delta)
    quotient, remainder = divmod(numerator, denominator)
    return quotient if remainder == 0 else None


def _quantity_from_units(units: int, quantum: Decimal) -> Decimal:
    quantum_coefficient, exponent = _unsigned_coefficient(quantum)
    coefficient = units * quantum_coefficient
    while coefficient % 10 == 0:
        coefficient //= 10
        exponent += 1
    if coefficient.bit_length() > 113:  # bound conversion work; exact digit check follows
        raise ProtectionError("valid_target_allocation_required")
    digits = tuple(int(character) for character in str(coefficient))
    result = Decimal((0, digits, exponent))
    if not _supported_decimal(result, max_significant_digits=32):
        raise ProtectionError("valid_target_allocation_required")
    return result


def _unsigned_coefficient(value: Decimal) -> tuple[int, int]:
    parts = value.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int):
        raise ProtectionError("valid_target_allocation_required")
    coefficient = 0
    for digit in parts.digits:
        coefficient = coefficient * 10 + digit
    return coefficient, exponent
