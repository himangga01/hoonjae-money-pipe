"""Fail-closed promotion gate for venue-atomic first-fill protection."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Self

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType
from money_pipe.domain.errors import SafeDomainError
from money_pipe.exchange.gate.capabilities import AtomicProtectionAttestation


class ProtectionEvidenceError(SafeDomainError):
    """Protection evidence or its requested runtime context is malformed."""


_PROTECTION_EVIDENCE_SEAL: Final = object()


class ProtectionEligibility(StrEnum):
    """Protection-only outcome; no value grants order authority."""

    TESTNET_ONLY = "TESTNET_ONLY"
    LIVE_EVIDENCE_ELIGIBLE = "LIVE_EVIDENCE_ELIGIBLE"


@dataclass(frozen=True, slots=True)
class ProtectionEvidenceRequest:
    """Exact runtime context for which capability evidence is requested."""

    market_type: MarketType
    adapter_hash: str
    schema_hash: str
    policy_hash: str


@dataclass(frozen=True, slots=True, init=False)
class ProtectionEvidenceDecision:
    """A narrow evidence-gate result that never unlocks live by itself."""

    eligibility: ProtectionEligibility
    reason_code: str | None
    attestation_hash: str | None
    live_authority_granted: bool = False
    _seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise ProtectionEvidenceError("protection_evidence_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        eligibility: ProtectionEligibility,
        reason_code: str | None,
        attestation_hash: str | None,
    ) -> Self:
        decision = object.__new__(cls)
        for name, value in (
            ("eligibility", eligibility),
            ("reason_code", reason_code),
            ("attestation_hash", attestation_hash),
            ("live_authority_granted", False),
            ("_seal", _PROTECTION_EVIDENCE_SEAL),
        ):
            object.__setattr__(decision, name, value)
        return decision


class ProtectionEvidenceGate:
    """Immutable capability registry with fail-closed exact-context matching."""

    __slots__ = ("_attestations",)

    def __init__(
        self,
        attestations: tuple[AtomicProtectionAttestation, ...] = (),
    ) -> None:
        if (
            not isinstance(attestations, tuple)
            or any(not isinstance(item, AtomicProtectionAttestation) for item in attestations)
        ):
            raise ProtectionEvidenceError("atomic_protection_attestations_required")
        self._attestations = attestations

    def evaluate(
        self,
        request: ProtectionEvidenceRequest,
    ) -> ProtectionEvidenceDecision:
        _require_request(request)
        if not self._attestations:
            return ProtectionEvidenceDecision._mint(
                eligibility=ProtectionEligibility.TESTNET_ONLY,
                reason_code="atomic_protection_evidence_missing",
                attestation_hash=None,
            )
        matching = tuple(
            item
            for item in self._attestations
            if (
                item.market_type is request.market_type
                and item.adapter_hash == request.adapter_hash
                and item.schema_hash == request.schema_hash
                and item.policy_hash == request.policy_hash
                and item.protected_from_first_fill
                and item.survives_database_outage
                and item.non_reversing_exit
            )
        )
        if len(matching) != 1:
            return ProtectionEvidenceDecision._mint(
                eligibility=ProtectionEligibility.TESTNET_ONLY,
                reason_code="atomic_protection_context_mismatch",
                attestation_hash=None,
            )
        return ProtectionEvidenceDecision._mint(
            eligibility=ProtectionEligibility.LIVE_EVIDENCE_ELIGIBLE,
            reason_code=None,
            attestation_hash=matching[0].attestation_hash,
        )


def _require_request(request: ProtectionEvidenceRequest) -> None:
    if not isinstance(request, ProtectionEvidenceRequest):
        raise ProtectionEvidenceError("protection_evidence_request_required")
    if not isinstance(request.market_type, MarketType):
        raise ProtectionEvidenceError("market_type_required")
    values = (request.adapter_hash, request.schema_hash, request.policy_hash)
    if any(not is_canonical_sha256_reference(value) for value in values):
        raise ProtectionEvidenceError("canonical_protection_context_hash_required")


def require_protection_evidence_decision(
    decision: object,
) -> ProtectionEvidenceDecision:
    """Accept only a decision minted by the protection evidence gate."""
    if (
        type(decision) is not ProtectionEvidenceDecision
        or getattr(decision, "_seal", None) is not _PROTECTION_EVIDENCE_SEAL
    ):
        raise ProtectionEvidenceError("trusted_protection_evidence_required")
    return decision
