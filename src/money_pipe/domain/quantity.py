"""Immutable venue quantity metadata used by deterministic execution."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class FuturesExecutionTerms:
    """Exact contract terms bound to preview, wire quantity, and reporting."""

    symbol: str
    metadata_hash: str
    quanto_multiplier: Decimal
    contract_quantum: Decimal
    contract_min: Decimal
    contract_max: Decimal
    price_tick: Decimal
