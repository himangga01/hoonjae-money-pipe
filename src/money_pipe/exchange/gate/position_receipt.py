"""Composition-scoped authority for one canonical Gate perpetual-position read."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Final, Self, final

from money_pipe.config import Environment, is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType, PositionDirection, VenueQuantityUnit
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import canonical_decimal_text, ensure_utc

GATE_POSITION_RECEIPT_SCHEMA = "GATE_POSITION_RECEIPT_V1"
_FACTORY_SEAL: Final = object()
_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9_.:-]{0,63}\Z")


class GatePositionReceiptAuthorityError(SafeDomainError):
    """Reject malformed, forged, or composition-mismatched position evidence."""


@dataclass(frozen=True, slots=True, init=False)
class GatePositionReceipt:
    """Opaque, immutable evidence from one authoritative Gate position read."""

    environment: Environment
    hashed_account: str
    market_type: MarketType
    symbol: str
    side: PositionDirection
    venue_position_quantity: Decimal
    quantity_unit: VenueQuantityUnit
    observed_at: datetime
    source_hash: str
    source_sequence: int
    receipt_hash: str
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise GatePositionReceiptAuthorityError(
            "gate_position_receipt_factory_required"
        )

    @classmethod
    def _mint(
        cls,
        *,
        factory_seal: object,
        issuer_seal: object,
        environment: Environment,
        hashed_account: str,
        market_type: MarketType,
        symbol: str,
        side: PositionDirection,
        venue_position_quantity: Decimal,
        quantity_unit: VenueQuantityUnit,
        observed_at: datetime,
        source_hash: str,
        source_sequence: int,
    ) -> Self:
        if factory_seal is not _FACTORY_SEAL:
            raise GatePositionReceiptAuthorityError(
                "gate_position_receipt_factory_required"
            )
        _validate_fields(
            environment=environment,
            hashed_account=hashed_account,
            market_type=market_type,
            symbol=symbol,
            side=side,
            venue_position_quantity=venue_position_quantity,
            quantity_unit=quantity_unit,
            observed_at=observed_at,
            source_hash=source_hash,
            source_sequence=source_sequence,
        )
        receipt = object.__new__(cls)
        values = (
            ("environment", environment),
            ("hashed_account", hashed_account),
            ("market_type", market_type),
            ("symbol", symbol),
            ("side", side),
            ("venue_position_quantity", venue_position_quantity),
            ("quantity_unit", quantity_unit),
            ("observed_at", observed_at),
            ("source_hash", source_hash),
            ("source_sequence", source_sequence),
        )
        for name, value in values:
            object.__setattr__(receipt, name, value)
        object.__setattr__(receipt, "receipt_hash", _receipt_hash(receipt))
        object.__setattr__(receipt, "_issuer_seal", issuer_seal)
        return receipt


@final
class GatePositionReceiptIssuer:
    """Trusted Gate adapter side of one process-composition authority pair."""

    __slots__ = ("_issuer_seal",)

    def __new__(cls) -> Self:
        raise GatePositionReceiptAuthorityError(
            "gate_position_receipt_authority_factory_required"
        )

    @classmethod
    def _create(cls, factory_seal: object, issuer_seal: object) -> Self:
        if factory_seal is not _FACTORY_SEAL:
            raise GatePositionReceiptAuthorityError(
                "gate_position_receipt_authority_factory_required"
            )
        issuer = object.__new__(cls)
        object.__setattr__(issuer, "_issuer_seal", issuer_seal)
        return issuer

    def issue(
        self,
        *,
        environment: Environment,
        hashed_account: str,
        market_type: MarketType,
        symbol: str,
        side: PositionDirection,
        venue_position_quantity: Decimal,
        quantity_unit: VenueQuantityUnit,
        observed_at: datetime,
        source_hash: str,
        source_sequence: int,
    ) -> GatePositionReceipt:
        """Validate and mint one exact position snapshot."""
        return GatePositionReceipt._mint(
            factory_seal=_FACTORY_SEAL,
            issuer_seal=self._issuer_seal,
            environment=environment,
            hashed_account=hashed_account,
            market_type=market_type,
            symbol=symbol,
            side=side,
            venue_position_quantity=venue_position_quantity,
            quantity_unit=quantity_unit,
            observed_at=observed_at,
            source_hash=source_hash,
            source_sequence=source_sequence,
        )

    def __setattr__(self, name: str, value: object) -> None:
        del name, value
        raise AttributeError("gate_position_receipt_issuer_immutable")


@final
class GatePositionReceiptVerifier:
    """Persistence-side verifier paired to exactly one trusted Gate issuer."""

    __slots__ = ("_issuer_seal",)

    def __new__(cls) -> Self:
        raise GatePositionReceiptAuthorityError(
            "gate_position_receipt_authority_factory_required"
        )

    @classmethod
    def _create(cls, factory_seal: object, issuer_seal: object) -> Self:
        if factory_seal is not _FACTORY_SEAL:
            raise GatePositionReceiptAuthorityError(
                "gate_position_receipt_authority_factory_required"
            )
        verifier = object.__new__(cls)
        object.__setattr__(verifier, "_issuer_seal", issuer_seal)
        return verifier

    def verify(self, receipt: object) -> GatePositionReceipt:
        """Require this composition's seal and an unchanged canonical hash."""
        if (
            type(receipt) is not GatePositionReceipt
            or getattr(receipt, "_issuer_seal", None) is not self._issuer_seal
        ):
            raise GatePositionReceiptAuthorityError(
                "trusted_gate_position_receipt_required"
            )
        try:
            _validate_fields(
                environment=receipt.environment,
                hashed_account=receipt.hashed_account,
                market_type=receipt.market_type,
                symbol=receipt.symbol,
                side=receipt.side,
                venue_position_quantity=receipt.venue_position_quantity,
                quantity_unit=receipt.quantity_unit,
                observed_at=receipt.observed_at,
                source_hash=receipt.source_hash,
                source_sequence=receipt.source_sequence,
            )
            valid = (
                is_canonical_sha256_reference(receipt.receipt_hash)
                and receipt.receipt_hash == _receipt_hash(receipt)
            )
        except (AttributeError, TypeError, ValueError, ArithmeticError):
            valid = False
        if not valid:
            raise GatePositionReceiptAuthorityError(
                "trusted_gate_position_receipt_required"
            )
        return receipt

    def __setattr__(self, name: str, value: object) -> None:
        del name, value
        raise AttributeError("gate_position_receipt_verifier_immutable")


@dataclass(frozen=True, slots=True)
class GatePositionReceiptAuthorityPair:
    """Composition-only issuer/verifier pair for authoritative Gate reads."""

    issuer: GatePositionReceiptIssuer
    verifier: GatePositionReceiptVerifier


def create_gate_position_receipt_authority_pair() -> GatePositionReceiptAuthorityPair:
    """Create a fresh pair; another pair cannot verify its receipts."""
    issuer_seal = object()
    return GatePositionReceiptAuthorityPair(
        issuer=GatePositionReceiptIssuer._create(_FACTORY_SEAL, issuer_seal),
        verifier=GatePositionReceiptVerifier._create(_FACTORY_SEAL, issuer_seal),
    )


def _validate_fields(
    *,
    environment: object,
    hashed_account: object,
    market_type: object,
    symbol: object,
    side: object,
    venue_position_quantity: object,
    quantity_unit: object,
    observed_at: object,
    source_hash: object,
    source_sequence: object,
) -> None:
    if not isinstance(environment, Environment):
        raise GatePositionReceiptAuthorityError("environment_required")
    if (
        not isinstance(hashed_account, str)
        or not is_canonical_sha256_reference(hashed_account)
    ):
        raise GatePositionReceiptAuthorityError(
            "canonical_hashed_account_required"
        )
    if market_type is not MarketType.PERPETUAL:
        raise GatePositionReceiptAuthorityError("perpetual_market_required")
    if not isinstance(symbol, str) or _SYMBOL.fullmatch(symbol) is None:
        raise GatePositionReceiptAuthorityError(
            "canonical_perpetual_symbol_required"
        )
    if not isinstance(side, PositionDirection):
        raise GatePositionReceiptAuthorityError("position_side_required")
    if (
        not isinstance(venue_position_quantity, Decimal)
        or not venue_position_quantity.is_finite()
        or venue_position_quantity < 0
        or not _database_quantity_supported(venue_position_quantity)
    ):
        raise GatePositionReceiptAuthorityError(
            "nonnegative_contract_quantity_required"
        )
    if quantity_unit is not VenueQuantityUnit.CONTRACT:
        raise GatePositionReceiptAuthorityError("contract_unit_required")
    if not isinstance(observed_at, datetime):
        raise GatePositionReceiptAuthorityError("utc_observed_at_required")
    try:
        ensure_utc(observed_at)
    except (TypeError, ValueError):
        raise GatePositionReceiptAuthorityError("utc_observed_at_required") from None
    if (
        not isinstance(source_hash, str)
        or not is_canonical_sha256_reference(source_hash)
    ):
        raise GatePositionReceiptAuthorityError("canonical_source_hash_required")
    if (
        isinstance(source_sequence, bool)
        or not isinstance(source_sequence, int)
        or source_sequence < 0
    ):
        raise GatePositionReceiptAuthorityError(
            "nonnegative_source_sequence_required"
        )


def _database_quantity_supported(value: Decimal) -> bool:
    canonical = canonical_decimal_text(value)
    integer, _, fractional = canonical.partition(".")
    return len(integer.lstrip("-")) <= 20 and len(fractional) <= 18


def _receipt_hash(receipt: GatePositionReceipt) -> str:
    canonical = json.dumps(
        (
            GATE_POSITION_RECEIPT_SCHEMA,
            receipt.environment.value,
            receipt.hashed_account,
            receipt.market_type.value,
            receipt.symbol,
            receipt.side.value,
            canonical_decimal_text(receipt.venue_position_quantity),
            receipt.quantity_unit.value,
            _canonical_time(receipt.observed_at),
            receipt.source_hash,
            receipt.source_sequence,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _canonical_time(value: datetime) -> str:
    ensure_utc(value)
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = [
    "GATE_POSITION_RECEIPT_SCHEMA",
    "GatePositionReceipt",
    "GatePositionReceiptAuthorityError",
    "GatePositionReceiptAuthorityPair",
    "GatePositionReceiptIssuer",
    "GatePositionReceiptVerifier",
    "create_gate_position_receipt_authority_pair",
]
