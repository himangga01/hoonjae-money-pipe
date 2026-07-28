"""Fail-closed promotion gate for venue-atomic first-fill protection."""

from dataclasses import dataclass
from enum import StrEnum

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType
from money_pipe.domain.errors import SafeDomainError
from money_pipe.exchange.gate.capabilities import AtomicProtectionAttestation


class ProtectionEvidenceError(SafeDomainError):
    """Protection evidence or its requested runtime context is malformed."""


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


@dataclass(frozen=True, slots=True)
class ProtectionEvidenceDecision:
    """A narrow evidence-gate result that never unlocks live by itself."""

    eligibility: ProtectionEligibility
    reason_code: str | None
    attestation_hash: str | None
    live_authority_granted: bool = False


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
            return ProtectionEvidenceDecision(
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
            return ProtectionEvidenceDecision(
                eligibility=ProtectionEligibility.TESTNET_ONLY,
                reason_code="atomic_protection_context_mismatch",
                attestation_hash=None,
            )
        return ProtectionEvidenceDecision(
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
