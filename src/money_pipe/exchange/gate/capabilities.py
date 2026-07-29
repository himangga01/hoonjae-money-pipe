"""Verified Gate venue-atomic protection capability evidence."""

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Final, Self

from money_pipe.config import Environment, is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import canonical_decimal_text

ATOMIC_PROTECTION_SCHEMA = "GATE_ATOMIC_PROTECTION_V1"
_ATOMIC_PROTECTION_FACTORY_SEAL: Final = object()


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


@dataclass(frozen=True, slots=True, init=False)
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
    evidence_hash: str
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise AtomicProtectionError("atomic_protection_evidence_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        factory_seal: object,
        issuer_seal: object,
        environment: Environment,
        market_type: MarketType,
        binding: ProtectionBinding,
        price_source: StopPriceSource,
        first_partial_fill: Decimal,
        protected_quantity_during_db_outage: Decimal,
        final_owned_exposure: Decimal,
        reverse_exposure: Decimal,
        database_disconnected_during_probe: bool,
        protection_working_during_outage: bool,
        exit_reduce_only: bool,
        adapter_hash: str,
        schema_hash: str,
        policy_hash: str,
        contract_run_hash: str,
    ) -> Self:
        if factory_seal is not _ATOMIC_PROTECTION_FACTORY_SEAL:
            raise AtomicProtectionError(
                "atomic_protection_evidence_factory_required"
            )
        values = {
            "environment": environment,
            "market_type": market_type,
            "binding": binding,
            "price_source": price_source,
            "first_partial_fill": first_partial_fill,
            "protected_quantity_during_db_outage": (
                protected_quantity_during_db_outage
            ),
            "final_owned_exposure": final_owned_exposure,
            "reverse_exposure": reverse_exposure,
            "database_disconnected_during_probe": (
                database_disconnected_during_probe
            ),
            "protection_working_during_outage": protection_working_during_outage,
            "exit_reduce_only": exit_reduce_only,
            "adapter_hash": adapter_hash,
            "schema_hash": schema_hash,
            "policy_hash": policy_hash,
            "contract_run_hash": contract_run_hash,
        }
        evidence = object.__new__(cls)
        for name, value in values.items():
            object.__setattr__(evidence, name, value)
        object.__setattr__(
            evidence,
            "evidence_hash",
            _contract_evidence_hash(evidence),
        )
        object.__setattr__(evidence, "_issuer_seal", issuer_seal)
        return evidence


@dataclass(frozen=True, slots=True, init=False)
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
    source_evidence_hash: str
    attestation_hash: str
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise AtomicProtectionError(
            "atomic_protection_attestation_factory_required"
        )

    @classmethod
    def _mint(
        cls,
        *,
        factory_seal: object,
        issuer_seal: object,
        evidence: AtomicProtectionContractEvidence,
    ) -> Self:
        if factory_seal is not _ATOMIC_PROTECTION_FACTORY_SEAL:
            raise AtomicProtectionError(
                "atomic_protection_attestation_factory_required"
            )
        attestation = object.__new__(cls)
        values = (
            ("schema", ATOMIC_PROTECTION_SCHEMA),
            ("environment", evidence.environment),
            ("market_type", evidence.market_type),
            ("binding", evidence.binding),
            ("price_source", evidence.price_source),
            ("protected_from_first_fill", True),
            ("survives_database_outage", True),
            ("non_reversing_exit", True),
            ("adapter_hash", evidence.adapter_hash),
            ("schema_hash", evidence.schema_hash),
            ("policy_hash", evidence.policy_hash),
            ("contract_run_hash", evidence.contract_run_hash),
            ("source_evidence_hash", evidence.evidence_hash),
        )
        for name, value in values:
            object.__setattr__(attestation, name, value)
        object.__setattr__(
            attestation,
            "attestation_hash",
            _attestation_hash(attestation),
        )
        object.__setattr__(attestation, "_issuer_seal", issuer_seal)
        return attestation


class AtomicProtectionProbeIssuer:
    """Trusted Gate probe side of one composition-scoped evidence pair."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, *, factory_seal: object, issuer_seal: object) -> None:
        if factory_seal is not _ATOMIC_PROTECTION_FACTORY_SEAL:
            raise AtomicProtectionError(
                "atomic_protection_authority_factory_required"
            )
        self._issuer_seal = issuer_seal

    def issue(
        self,
        *,
        environment: Environment,
        market_type: MarketType,
        binding: ProtectionBinding,
        price_source: StopPriceSource,
        first_partial_fill: Decimal,
        protected_quantity_during_db_outage: Decimal,
        final_owned_exposure: Decimal,
        reverse_exposure: Decimal,
        database_disconnected_during_probe: bool,
        protection_working_during_outage: bool,
        exit_reduce_only: bool,
        adapter_hash: str,
        schema_hash: str,
        policy_hash: str,
        contract_run_hash: str,
    ) -> AtomicProtectionContractEvidence:
        return AtomicProtectionContractEvidence._mint(
            factory_seal=_ATOMIC_PROTECTION_FACTORY_SEAL,
            issuer_seal=self._issuer_seal,
            environment=environment,
            market_type=market_type,
            binding=binding,
            price_source=price_source,
            first_partial_fill=first_partial_fill,
            protected_quantity_during_db_outage=(
                protected_quantity_during_db_outage
            ),
            final_owned_exposure=final_owned_exposure,
            reverse_exposure=reverse_exposure,
            database_disconnected_during_probe=(
                database_disconnected_during_probe
            ),
            protection_working_during_outage=protection_working_during_outage,
            exit_reduce_only=exit_reduce_only,
            adapter_hash=adapter_hash,
            schema_hash=schema_hash,
            policy_hash=policy_hash,
            contract_run_hash=contract_run_hash,
        )


class AtomicProtectionVerifier:
    """Verify exact probe provenance and attestation source/hash binding."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, *, factory_seal: object, issuer_seal: object) -> None:
        if factory_seal is not _ATOMIC_PROTECTION_FACTORY_SEAL:
            raise AtomicProtectionError(
                "atomic_protection_authority_factory_required"
            )
        self._issuer_seal = issuer_seal

    def verify_evidence(
        self,
        evidence: object,
    ) -> AtomicProtectionContractEvidence:
        if (
            type(evidence) is not AtomicProtectionContractEvidence
            or getattr(evidence, "_issuer_seal", None) is not self._issuer_seal
        ):
            raise AtomicProtectionError(
                "trusted_atomic_protection_evidence_required"
            )
        try:
            hash_matches = (
                evidence.evidence_hash == _contract_evidence_hash(evidence)
            )
        except (AttributeError, TypeError, ValueError, ArithmeticError):
            hash_matches = False
        if not hash_matches:
            raise AtomicProtectionError(
                "trusted_atomic_protection_evidence_required"
            )
        return evidence

    def verify_attestation(
        self,
        attestation: object,
    ) -> AtomicProtectionAttestation:
        if (
            type(attestation) is not AtomicProtectionAttestation
            or getattr(attestation, "_issuer_seal", None)
            is not self._issuer_seal
        ):
            raise AtomicProtectionError(
                "trusted_atomic_protection_attestation_required"
            )
        try:
            valid = (
                attestation.schema == ATOMIC_PROTECTION_SCHEMA
                and attestation.environment is Environment.TESTNET
                and isinstance(attestation.market_type, MarketType)
                and isinstance(attestation.binding, ProtectionBinding)
                and isinstance(attestation.price_source, StopPriceSource)
                and attestation.protected_from_first_fill is True
                and attestation.survives_database_outage is True
                and attestation.non_reversing_exit is True
                and all(
                    is_canonical_sha256_reference(value)
                    for value in (
                        attestation.adapter_hash,
                        attestation.schema_hash,
                        attestation.policy_hash,
                        attestation.contract_run_hash,
                        attestation.source_evidence_hash,
                        attestation.attestation_hash,
                    )
                )
                and attestation.attestation_hash
                == _attestation_hash(attestation)
            )
        except (AttributeError, TypeError, ValueError, ArithmeticError):
            valid = False
        if not valid:
            raise AtomicProtectionError(
                "trusted_atomic_protection_attestation_required"
            )
        return attestation


@dataclass(frozen=True, slots=True)
class AtomicProtectionAuthorityPair:
    issuer: AtomicProtectionProbeIssuer
    verifier: AtomicProtectionVerifier


def create_atomic_protection_authority_pair() -> AtomicProtectionAuthorityPair:
    """Create one trusted probe/consumer pair for atomic protection evidence."""
    issuer_seal = object()
    return AtomicProtectionAuthorityPair(
        issuer=AtomicProtectionProbeIssuer(
            factory_seal=_ATOMIC_PROTECTION_FACTORY_SEAL,
            issuer_seal=issuer_seal,
        ),
        verifier=AtomicProtectionVerifier(
            factory_seal=_ATOMIC_PROTECTION_FACTORY_SEAL,
            issuer_seal=issuer_seal,
        ),
    )


def verify_atomic_protection(
    evidence: AtomicProtectionContractEvidence,
    *,
    verifier: AtomicProtectionVerifier,
) -> AtomicProtectionAttestation:
    """Verify observed testnet behavior and bind it to adapter/schema/policy hashes."""
    if not isinstance(verifier, AtomicProtectionVerifier):
        raise AtomicProtectionError(
            "atomic_protection_verifier_required"
        )
    evidence = verifier.verify_evidence(evidence)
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
    return AtomicProtectionAttestation._mint(
        factory_seal=_ATOMIC_PROTECTION_FACTORY_SEAL,
        issuer_seal=verifier._issuer_seal,
        evidence=evidence,
    )


def _contract_evidence_hash(
    evidence: AtomicProtectionContractEvidence,
) -> str:
    canonical = json.dumps(
        (
            "GATE_ATOMIC_PROTECTION_PROBE_V1",
            evidence.environment.value,
            evidence.market_type.value,
            evidence.binding.value,
            evidence.price_source.value,
            canonical_decimal_text(evidence.first_partial_fill),
            canonical_decimal_text(evidence.protected_quantity_during_db_outage),
            canonical_decimal_text(evidence.final_owned_exposure),
            canonical_decimal_text(evidence.reverse_exposure),
            evidence.database_disconnected_during_probe,
            evidence.protection_working_during_outage,
            evidence.exit_reduce_only,
            evidence.adapter_hash,
            evidence.schema_hash,
            evidence.policy_hash,
            evidence.contract_run_hash,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _attestation_hash(attestation: AtomicProtectionAttestation) -> str:
    canonical = json.dumps(
        (
            attestation.schema,
            attestation.environment.value,
            attestation.market_type.value,
            attestation.binding.value,
            attestation.price_source.value,
            attestation.protected_from_first_fill,
            attestation.survives_database_outage,
            attestation.non_reversing_exit,
            attestation.adapter_hash,
            attestation.schema_hash,
            attestation.policy_hash,
            attestation.contract_run_hash,
            attestation.source_evidence_hash,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _positive(value: Decimal, *, code: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise AtomicProtectionError(code)


def _nonnegative(value: Decimal, *, code: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise AtomicProtectionError(code)
