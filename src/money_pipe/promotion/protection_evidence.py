"""Fail-closed promotion gate for venue-atomic first-fill protection."""

import hashlib
import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Self

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType
from money_pipe.domain.errors import SafeDomainError
from money_pipe.exchange.gate.capabilities import AtomicProtectionAttestation
from money_pipe.exchange.gate.capabilities import (
    AtomicProtectionError,
    AtomicProtectionVerifier,
)


class ProtectionEvidenceError(SafeDomainError):
    """Protection evidence or its requested runtime context is malformed."""


_PROTECTION_EVIDENCE_FACTORY_SEAL: Final = object()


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
    decision_hash: str
    live_authority_granted: bool = False
    _seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise ProtectionEvidenceError("protection_evidence_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        factory_seal: object,
        issuer_seal: object,
        eligibility: ProtectionEligibility,
        reason_code: str | None,
        attestation_hash: str | None,
    ) -> Self:
        if factory_seal is not _PROTECTION_EVIDENCE_FACTORY_SEAL:
            raise ProtectionEvidenceError("protection_evidence_factory_required")
        decision = object.__new__(cls)
        for name, value in (
            ("eligibility", eligibility),
            ("reason_code", reason_code),
            ("attestation_hash", attestation_hash),
            ("live_authority_granted", False),
            ("_seal", issuer_seal),
        ):
            object.__setattr__(decision, name, value)
        object.__setattr__(
            decision,
            "decision_hash",
            _decision_hash(decision),
        )
        return decision


class ProtectionEvidenceDecisionVerifier:
    """Live-activation side paired to exactly one protection evidence gate."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, *, factory_seal: object, issuer_seal: object) -> None:
        if factory_seal is not _PROTECTION_EVIDENCE_FACTORY_SEAL:
            raise ProtectionEvidenceError(
                "protection_evidence_verifier_factory_required"
            )
        self._issuer_seal = issuer_seal

    def verify(self, decision: object) -> ProtectionEvidenceDecision:
        if (
            type(decision) is not ProtectionEvidenceDecision
            or getattr(decision, "_seal", None) is not self._issuer_seal
        ):
            raise ProtectionEvidenceError("trusted_protection_evidence_required")
        try:
            valid = (
                decision.live_authority_granted is False
                and (
                    (
                        decision.eligibility
                        is ProtectionEligibility.LIVE_EVIDENCE_ELIGIBLE
                        and decision.reason_code is None
                        and is_canonical_sha256_reference(
                            decision.attestation_hash
                        )
                    )
                    or (
                        decision.eligibility is ProtectionEligibility.TESTNET_ONLY
                        and isinstance(decision.reason_code, str)
                        and bool(decision.reason_code)
                        and decision.attestation_hash is None
                    )
                )
                and is_canonical_sha256_reference(decision.decision_hash)
                and decision.decision_hash == _decision_hash(decision)
            )
        except (AttributeError, TypeError, ValueError):
            valid = False
        if not valid:
            raise ProtectionEvidenceError("trusted_protection_evidence_required")
        return decision


class ProtectionEvidenceGate:
    """Immutable capability registry with fail-closed exact-context matching."""

    __slots__ = ("_attestations", "_decision_seal", "_verifier")

    def __init__(
        self,
        attestations: tuple[AtomicProtectionAttestation, ...] = (),
        *,
        attestation_verifier: AtomicProtectionVerifier | None = None,
    ) -> None:
        if (
            not isinstance(attestations, tuple)
        ):
            raise ProtectionEvidenceError("atomic_protection_attestations_required")
        verified: list[AtomicProtectionAttestation] = []
        if attestations:
            if not isinstance(attestation_verifier, AtomicProtectionVerifier):
                raise ProtectionEvidenceError(
                    "atomic_protection_attestation_verifier_required"
                )
            for item in attestations:
                try:
                    verified.append(
                        attestation_verifier.verify_attestation(item)
                    )
                except AtomicProtectionError:
                    raise ProtectionEvidenceError(
                        "trusted_atomic_protection_attestation_required"
                    ) from None
        self._attestations = tuple(verified)
        self._decision_seal = object()
        self._verifier = ProtectionEvidenceDecisionVerifier(
            factory_seal=_PROTECTION_EVIDENCE_FACTORY_SEAL,
            issuer_seal=self._decision_seal,
        )

    @property
    def verifier(self) -> ProtectionEvidenceDecisionVerifier:
        """Return the live-activation verifier paired to this exact gate."""
        return self._verifier

    def evaluate(
        self,
        request: ProtectionEvidenceRequest,
    ) -> ProtectionEvidenceDecision:
        _require_request(request)
        if not self._attestations:
            return ProtectionEvidenceDecision._mint(
                factory_seal=_PROTECTION_EVIDENCE_FACTORY_SEAL,
                issuer_seal=self._decision_seal,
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
                factory_seal=_PROTECTION_EVIDENCE_FACTORY_SEAL,
                issuer_seal=self._decision_seal,
                eligibility=ProtectionEligibility.TESTNET_ONLY,
                reason_code="atomic_protection_context_mismatch",
                attestation_hash=None,
            )
        return ProtectionEvidenceDecision._mint(
            factory_seal=_PROTECTION_EVIDENCE_FACTORY_SEAL,
            issuer_seal=self._decision_seal,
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
    *,
    verifier: ProtectionEvidenceDecisionVerifier,
) -> ProtectionEvidenceDecision:
    """Accept only a decision minted by the protection evidence gate."""
    if not isinstance(verifier, ProtectionEvidenceDecisionVerifier):
        raise ProtectionEvidenceError("protection_evidence_verifier_required")
    return verifier.verify(decision)


def _decision_hash(decision: ProtectionEvidenceDecision) -> str:
    canonical = json.dumps(
        (
            "PROTECTION_EVIDENCE_DECISION_V1",
            decision.eligibility.value,
            decision.reason_code,
            decision.attestation_hash,
            decision.live_authority_granted,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()
