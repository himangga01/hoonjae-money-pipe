"""Verified Gate venue-atomic protection capability evidence."""

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from money_pipe.config import Environment, is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import canonical_decimal_text

ATOMIC_PROTECTION_SCHEMA = "GATE_ATOMIC_PROTECTION_V1"


class AtomicProtectionError(SafeDomainError):
    """A claimed venue-atomic protection path lacks contract evidence."""


class ProtectionBinding(StrEnum):
    """Gate primitive binding that remains at the venue during DB outage."""

    ATTACHED_ORDER = "ATTACHED_ORDER"
    POSITION_BOUND = "POSITION_BOUND"


class StopPriceSource(StrEnum):
    """Closed trigger-price sources accepted by the evidence gate."""

    MARK_PRICE = "MARK_PRICE"
    LAST_PRICE = "LAST_PRICE"


@dataclass(frozen=True, slots=True)
class AtomicProtectionContractEvidence:
    """Observed outcomes from one immutable Gate testnet contract run."""

    environment: Environment
    market_type: MarketType
    binding: ProtectionBinding
    price_source: StopPriceSource
    first_partial_fill: Decimal
    protected_quantity_during_db_outage: Decimal
    final_owned_exposure: Decimal
    reverse_exposure: Decimal
    database_disconnected_during_probe: bool
    protection_working_during_outage: bool
    exit_reduce_only: bool
    adapter_hash: str
    schema_hash: str
    policy_hash: str
    contract_run_hash: str


@dataclass(frozen=True, slots=True)
class AtomicProtectionAttestation:
    """Canonical capability proof; it does not itself grant live authority."""

    schema: str
    environment: Environment
    market_type: MarketType
    binding: ProtectionBinding
    price_source: StopPriceSource
    protected_from_first_fill: bool
    survives_database_outage: bool
    non_reversing_exit: bool
    adapter_hash: str
    schema_hash: str
    policy_hash: str
    contract_run_hash: str
    attestation_hash: str


def verify_atomic_protection(
    evidence: AtomicProtectionContractEvidence,
) -> AtomicProtectionAttestation:
    """Verify observed testnet behavior and bind it to adapter/schema/policy hashes."""
    if not isinstance(evidence, AtomicProtectionContractEvidence):
        raise AtomicProtectionError("atomic_protection_evidence_required")
    if evidence.environment is not Environment.TESTNET:
        raise AtomicProtectionError("testnet_contract_evidence_required")
    if not isinstance(evidence.market_type, MarketType):
        raise AtomicProtectionError("market_type_required")
    expected_binding = {
        MarketType.SPOT: ProtectionBinding.ATTACHED_ORDER,
        MarketType.PERPETUAL: ProtectionBinding.POSITION_BOUND,
    }[evidence.market_type]
    if evidence.binding is not expected_binding:
        raise AtomicProtectionError("market_protection_binding_mismatch")
    if evidence.price_source is not StopPriceSource.MARK_PRICE:
        raise AtomicProtectionError("mark_price_stop_required")

    _positive(evidence.first_partial_fill, code="positive_first_partial_fill_required")
    _nonnegative(
        evidence.protected_quantity_during_db_outage,
        code="nonnegative_protected_quantity_required",
    )
    _nonnegative(
        evidence.final_owned_exposure,
        code="nonnegative_final_exposure_required",
    )
    _nonnegative(evidence.reverse_exposure, code="nonnegative_reverse_exposure_required")
    if evidence.protected_quantity_during_db_outage != evidence.first_partial_fill:
        raise AtomicProtectionError("first_fill_not_fully_protected")
    if evidence.database_disconnected_during_probe is not True:
        raise AtomicProtectionError("database_outage_probe_required")
    if evidence.protection_working_during_outage is not True:
        raise AtomicProtectionError("venue_protection_not_working")
    if evidence.exit_reduce_only is not True:
        raise AtomicProtectionError("reduce_only_exit_required")
    if evidence.final_owned_exposure != 0:
        raise AtomicProtectionError("stop_did_not_reach_zero")
    if evidence.reverse_exposure != 0:
        raise AtomicProtectionError("reverse_exposure_detected")

    context_hashes = (
        evidence.adapter_hash,
        evidence.schema_hash,
        evidence.policy_hash,
        evidence.contract_run_hash,
    )
    if any(not is_canonical_sha256_reference(value) for value in context_hashes):
        raise AtomicProtectionError("canonical_protection_context_hash_required")
    if len(set(context_hashes)) != len(context_hashes):
        raise AtomicProtectionError("protection_context_hashes_must_be_distinct")
    canonical = json.dumps(
        (
            ATOMIC_PROTECTION_SCHEMA,
            evidence.environment.value,
            evidence.market_type.value,
            evidence.binding.value,
            evidence.price_source.value,
            canonical_decimal_text(evidence.first_partial_fill),
            canonical_decimal_text(evidence.protected_quantity_during_db_outage),
            canonical_decimal_text(evidence.final_owned_exposure),
            canonical_decimal_text(evidence.reverse_exposure),
            *context_hashes,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return AtomicProtectionAttestation(
        schema=ATOMIC_PROTECTION_SCHEMA,
        environment=evidence.environment,
        market_type=evidence.market_type,
        binding=evidence.binding,
        price_source=evidence.price_source,
        protected_from_first_fill=True,
        survives_database_outage=True,
        non_reversing_exit=True,
        adapter_hash=evidence.adapter_hash,
        schema_hash=evidence.schema_hash,
        policy_hash=evidence.policy_hash,
        contract_run_hash=evidence.contract_run_hash,
        attestation_hash="sha256:" + hashlib.sha256(canonical).hexdigest(),
    )


def _positive(value: Decimal, *, code: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise AtomicProtectionError(code)


def _nonnegative(value: Decimal, *, code: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise AtomicProtectionError(code)
