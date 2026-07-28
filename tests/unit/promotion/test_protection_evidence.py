"""Fail-closed live eligibility from atomic protection evidence."""

from dataclasses import replace
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import MarketType
from money_pipe.exchange.gate.capabilities import (
    AtomicProtectionContractEvidence,
    ProtectionBinding,
    StopPriceSource,
    verify_atomic_protection,
)
from money_pipe.promotion.protection_evidence import (
    ProtectionEvidenceGate,
    ProtectionEligibility,
    ProtectionEvidenceRequest,
)

HASH_A = "sha256:" + ("a" * 64)
HASH_B = "sha256:" + ("b" * 64)
HASH_C = "sha256:" + ("c" * 64)
HASH_D = "sha256:" + ("d" * 64)


def _attestation():
    return verify_atomic_protection(
        AtomicProtectionContractEvidence(
            environment=Environment.TESTNET,
            market_type=MarketType.PERPETUAL,
            binding=ProtectionBinding.POSITION_BOUND,
            price_source=StopPriceSource.MARK_PRICE,
            first_partial_fill=Decimal("2"),
            protected_quantity_during_db_outage=Decimal("2"),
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
    )


def _request() -> ProtectionEvidenceRequest:
    return ProtectionEvidenceRequest(
        market_type=MarketType.PERPETUAL,
        adapter_hash=HASH_A,
        schema_hash=HASH_B,
        policy_hash=HASH_C,
    )


@pytest.mark.unit
def test_missing_capability_is_permanently_testnet_only_by_default() -> None:
    result = ProtectionEvidenceGate().evaluate(_request())

    assert result.eligibility is ProtectionEligibility.TESTNET_ONLY
    assert result.reason_code == "atomic_protection_evidence_missing"
    assert result.live_authority_granted is False


@pytest.mark.unit
def test_verified_matching_capability_only_satisfies_the_protection_gate() -> None:
    result = ProtectionEvidenceGate((_attestation(),)).evaluate(_request())

    assert result.eligibility is ProtectionEligibility.LIVE_EVIDENCE_ELIGIBLE
    assert result.reason_code is None
    assert result.live_authority_granted is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "evidence_request",
    [
        replace(_request(), market_type=MarketType.SPOT),
        replace(_request(), adapter_hash=HASH_D),
        replace(_request(), schema_hash=HASH_D),
        replace(_request(), policy_hash=HASH_D),
    ],
)
def test_stale_or_cross_market_capability_remains_testnet_only(
    evidence_request: ProtectionEvidenceRequest,
) -> None:
    result = ProtectionEvidenceGate((_attestation(),)).evaluate(evidence_request)

    assert result.eligibility is ProtectionEligibility.TESTNET_ONLY
    assert result.reason_code == "atomic_protection_context_mismatch"
    assert result.live_authority_granted is False
