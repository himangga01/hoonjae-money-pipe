"""Gate atomic first-fill protection capability contracts."""
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import MarketType
from money_pipe.exchange.gate.capabilities import (
    AtomicProtectionAuthorityPair,
    AtomicProtectionContractEvidence,
    AtomicProtectionError,
    ProtectionBinding,
    StopPriceSource,
    create_atomic_protection_authority_pair,
    verify_atomic_protection,
)

HASH_A = "sha256:" + ("a" * 64)
HASH_B = "sha256:" + ("b" * 64)
HASH_C = "sha256:" + ("c" * 64)
HASH_D = "sha256:" + ("d" * 64)
PROBE_AUTHORITY = create_atomic_protection_authority_pair()


def _evidence(
    market_type: MarketType,
    *,
    authority: AtomicProtectionAuthorityPair = PROBE_AUTHORITY,
    **overrides: object,
) -> AtomicProtectionContractEvidence:
    values: dict[str, object] = {
        "environment": Environment.TESTNET,
        "market_type": market_type,
        "binding": (
            ProtectionBinding.ATTACHED_ORDER
            if market_type is MarketType.SPOT
            else ProtectionBinding.POSITION_BOUND
        ),
        "price_source": StopPriceSource.MARK_PRICE,
        "first_partial_fill": Decimal("0.4"),
        "protected_quantity_during_db_outage": Decimal("0.4"),
        "final_owned_exposure": Decimal("0"),
        "reverse_exposure": Decimal("0"),
        "database_disconnected_during_probe": True,
        "protection_working_during_outage": True,
        "exit_reduce_only": True,
        "adapter_hash": HASH_A,
        "schema_hash": HASH_B,
        "policy_hash": HASH_C,
        "contract_run_hash": HASH_D,
    }
    values.update(overrides)
    return authority.issuer.issue(
        **values,  # type: ignore[arg-type]
    )


@pytest.mark.contract
@pytest.mark.parametrize("market_type", [MarketType.SPOT, MarketType.PERPETUAL])
def test_atomic_protection_survives_database_outage_from_first_partial_fill(
    market_type: MarketType,
) -> None:
    attestation = verify_atomic_protection(
        _evidence(market_type),
        verifier=PROBE_AUTHORITY.verifier,
    )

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
    evidence = _evidence(MarketType.PERPETUAL, **mutation)

    with pytest.raises(AtomicProtectionError, match=code):
        verify_atomic_protection(
            evidence,
            verifier=PROBE_AUTHORITY.verifier,
        )


@pytest.mark.contract
def test_market_binding_must_match_verified_gate_primitive() -> None:
    evidence = _evidence(
        MarketType.SPOT,
        binding=ProtectionBinding.POSITION_BOUND,
    )

    with pytest.raises(AtomicProtectionError, match="market_protection_binding_mismatch"):
        verify_atomic_protection(
            evidence,
            verifier=PROBE_AUTHORITY.verifier,
        )


@pytest.mark.contract
def test_foreign_probe_receipts_cannot_cross_the_trusted_verifier() -> None:
    foreign = create_atomic_protection_authority_pair()
    foreign_evidence = _evidence(
        MarketType.PERPETUAL,
        authority=foreign,
    )

    with pytest.raises(
        AtomicProtectionError,
        match="trusted_atomic_protection_evidence_required",
    ):
        verify_atomic_protection(
            foreign_evidence,
            verifier=PROBE_AUTHORITY.verifier,
        )

    foreign_attestation = verify_atomic_protection(
        foreign_evidence,
        verifier=foreign.verifier,
    )
    with pytest.raises(
        AtomicProtectionError,
        match="trusted_atomic_protection_attestation_required",
    ):
        PROBE_AUTHORITY.verifier.verify_attestation(foreign_attestation)


@pytest.mark.contract
def test_malformed_probe_receipt_fails_closed_at_hash_revalidation() -> None:
    evidence = _evidence(MarketType.PERPETUAL)
    object.__setattr__(evidence, "environment", "TESTNET")

    with pytest.raises(
        AtomicProtectionError,
        match="trusted_atomic_protection_evidence_required",
    ):
        verify_atomic_protection(
            evidence,
            verifier=PROBE_AUTHORITY.verifier,
        )
