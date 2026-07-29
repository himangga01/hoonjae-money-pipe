"""Gate perpetual-position receipt authority and canonical binding tests."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import MarketType, PositionDirection, VenueQuantityUnit
from money_pipe.exchange.gate.position_receipt import (
    GatePositionReceipt,
    GatePositionReceiptAuthorityError,
    GatePositionReceiptIssuer,
    GatePositionReceiptVerifier,
    create_gate_position_receipt_authority_pair,
)

ACCOUNT = "sha256:" + "a" * 64
SOURCE_HASH = "sha256:" + "b" * 64
OBSERVED_AT = datetime(2026, 7, 29, 3, 4, 5, 678901, tzinfo=UTC)


def _issue():
    authority = create_gate_position_receipt_authority_pair()
    receipt = authority.issuer.issue(
        environment=Environment.TESTNET,
        hashed_account=ACCOUNT,
        market_type=MarketType.PERPETUAL,
        symbol="SYN_USDT",
        side=PositionDirection.LONG,
        venue_position_quantity=Decimal("2.000"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        observed_at=OBSERVED_AT,
        source_hash=SOURCE_HASH,
        source_sequence=41,
    )
    return authority, receipt


def test_receipt_binds_exact_canonical_gate_position_snapshot() -> None:
    authority, receipt = _issue()

    assert authority.verifier.verify(receipt) is receipt
    assert receipt.environment is Environment.TESTNET
    assert receipt.hashed_account == ACCOUNT
    assert receipt.market_type is MarketType.PERPETUAL
    assert receipt.symbol == "SYN_USDT"
    assert receipt.side is PositionDirection.LONG
    assert receipt.venue_position_quantity == Decimal("2.000")
    assert receipt.quantity_unit is VenueQuantityUnit.CONTRACT
    assert receipt.observed_at == OBSERVED_AT
    assert receipt.source_hash == SOURCE_HASH
    assert receipt.source_sequence == 41
    assert receipt.receipt_hash.startswith("sha256:")
    assert len(receipt.receipt_hash) == 71


def test_receipt_and_authority_direct_construction_are_forbidden() -> None:
    with pytest.raises(
        GatePositionReceiptAuthorityError,
        match="gate_position_receipt_factory_required",
    ):
        GatePositionReceipt()  # type: ignore[call-arg]
    with pytest.raises(
        GatePositionReceiptAuthorityError,
        match="gate_position_receipt_authority_factory_required",
    ):
        GatePositionReceiptIssuer()  # type: ignore[call-arg]
    with pytest.raises(
        GatePositionReceiptAuthorityError,
        match="gate_position_receipt_authority_factory_required",
    ):
        GatePositionReceiptVerifier()  # type: ignore[call-arg]


def test_receipt_is_immutable_and_another_composition_cannot_verify_it() -> None:
    _, receipt = _issue()
    other = create_gate_position_receipt_authority_pair()

    with pytest.raises(FrozenInstanceError):
        receipt.source_sequence = 42  # type: ignore[misc]
    with pytest.raises(
        GatePositionReceiptAuthorityError,
        match="trusted_gate_position_receipt_required",
    ):
        other.verifier.verify(receipt)
    with pytest.raises(
        GatePositionReceiptAuthorityError,
        match="gate_position_receipt_factory_required",
    ):
        other.verifier.verify(replace(receipt, source_sequence=42))


@pytest.mark.parametrize(
    ("field", "value", "code"),
    (
        ("hashed_account", "raw-account", "canonical_hashed_account_required"),
        ("market_type", MarketType.SPOT, "perpetual_market_required"),
        ("symbol", " syn_usdt", "canonical_perpetual_symbol_required"),
        ("side", "LONG", "position_side_required"),
        (
            "venue_position_quantity",
            Decimal("-1"),
            "nonnegative_contract_quantity_required",
        ),
        ("quantity_unit", VenueQuantityUnit.BASE_ASSET, "contract_unit_required"),
        (
            "observed_at",
            datetime(2026, 7, 29, 3, 4, 5),
            "utc_observed_at_required",
        ),
        ("source_hash", "b" * 64, "canonical_source_hash_required"),
        ("source_sequence", True, "nonnegative_source_sequence_required"),
    ),
)
def test_issuer_rejects_noncanonical_or_nonperpetual_fields(
    field: str,
    value: object,
    code: str,
) -> None:
    authority = create_gate_position_receipt_authority_pair()
    values = {
        "environment": Environment.TESTNET,
        "hashed_account": ACCOUNT,
        "market_type": MarketType.PERPETUAL,
        "symbol": "SYN_USDT",
        "side": PositionDirection.LONG,
        "venue_position_quantity": Decimal("2"),
        "quantity_unit": VenueQuantityUnit.CONTRACT,
        "observed_at": OBSERVED_AT,
        "source_hash": SOURCE_HASH,
        "source_sequence": 41,
    }
    values[field] = value

    with pytest.raises(GatePositionReceiptAuthorityError, match=code):
        authority.issuer.issue(**values)  # type: ignore[arg-type]
