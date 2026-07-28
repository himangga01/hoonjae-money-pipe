"""Gate atomic first-fill protection capability contracts."""

from dataclasses import replace
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import MarketType
from money_pipe.exchange.gate.capabilities import (
    AtomicProtectionContractEvidence,
    AtomicProtectionError,
    ProtectionBinding,
    StopPriceSource,
    verify_atomic_protection,
)

HASH_A = "sha256:" + ("a" * 64)
HASH_B = "sha256:" + ("b" * 64)
HASH_C = "sha256:" + ("c" * 64)
HASH_D = "sha256:" + ("d" * 64)


def _evidence(market_type: MarketType) -> AtomicProtectionContractEvidence:
    return AtomicProtectionContractEvidence(
        environment=Environment.TESTNET,
        market_type=market_type,
        binding=(
            ProtectionBinding.ATTACHED_ORDER
            if market_type is MarketType.SPOT
            else ProtectionBinding.POSITION_BOUND
        ),
        price_source=StopPriceSource.MARK_PRICE,
        first_partial_fill=Decimal("0.4"),
        protected_quantity_during_db_outage=Decimal("0.4"),
        final_owned_exposure=Decimal("0"),
        reverse_exposure=Decimal("0"),
        database_disconnected_during_probe=True,
        protection_working_during_outage=True,
        exit_reduce_only=True,
        adapter_hash=HASH_A,
        schema_hash=HASH_B,
        policy_hash=HASH_C,
        contract_run_hash=HASH_D,
    )


@pytest.mark.contract
@pytest.mark.parametrize("market_type", [MarketType.SPOT, MarketType.PERPETUAL])
def test_atomic_protection_survives_database_outage_from_first_partial_fill(
    market_type: MarketType,
) -> None:
    attestation = verify_atomic_protection(_evidence(market_type))

    assert attestation.market_type is market_type
    assert attestation.environment is Environment.TESTNET
    assert attestation.protected_from_first_fill is True
    assert attestation.survives_database_outage is True
    assert attestation.non_reversing_exit is True
    assert attestation.attestation_hash.startswith("sha256:")


@pytest.mark.contract
@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ({"environment": Environment.LIVE}, "testnet_contract_evidence_required"),
        ({"price_source": StopPriceSource.LAST_PRICE}, "mark_price_stop_required"),
        (
            {"protected_quantity_during_db_outage": Decimal("0.3")},
            "first_fill_not_fully_protected",
        ),
        (
            {"database_disconnected_during_probe": False},
            "database_outage_probe_required",
        ),
        ({"protection_working_during_outage": False}, "venue_protection_not_working"),
        ({"exit_reduce_only": False}, "reduce_only_exit_required"),
        ({"final_owned_exposure": Decimal("0.1")}, "stop_did_not_reach_zero"),
        ({"reverse_exposure": Decimal("0.1")}, "reverse_exposure_detected"),
        ({"adapter_hash": HASH_B}, "protection_context_hashes_must_be_distinct"),
    ],
)
def test_atomic_protection_rejects_incomplete_or_self_reported_path(
    mutation: dict[str, object],
    code: str,
) -> None:
    evidence = replace(_evidence(MarketType.PERPETUAL), **mutation)

    with pytest.raises(AtomicProtectionError, match=code):
        verify_atomic_protection(evidence)


@pytest.mark.contract
def test_market_binding_must_match_verified_gate_primitive() -> None:
    evidence = replace(
        _evidence(MarketType.SPOT),
        binding=ProtectionBinding.POSITION_BOUND,
    )

    with pytest.raises(AtomicProtectionError, match="market_protection_binding_mismatch"):
        verify_atomic_protection(evidence)
