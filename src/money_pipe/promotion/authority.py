"""Opaque authority receipts joining research/testnet artifacts to promotion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final, Self

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.promotion.evidence import AutomatedPromotionEvidence

_PROMOTION_EVIDENCE_RECEIPT_SEAL: Final = object()


class PromotionEvidenceAuthorityError(PermissionError):
    """Raw or issuer-mismatched evidence cannot enter promotion service."""


@dataclass(frozen=True, slots=True, init=False)
class PromotionEvidenceReceipt:
    """Issuer-sealed evidence bound to authoritative research and testnet refs."""

    evidence: AutomatedPromotionEvidence
    evidence_hash: str
    research_run_hash: str
    research_scorecard_hash: str
    registry_snapshot_hash: str
    testnet_audit_hash: str
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise PromotionEvidenceAuthorityError(
            "promotion_evidence_receipt_factory_required"
        )

    @classmethod
    def _mint(
        cls,
        *,
        factory_seal: object,
        issuer_seal: object,
        evidence: AutomatedPromotionEvidence,
        research_run_hash: str,
        research_scorecard_hash: str,
        registry_snapshot_hash: str,
        testnet_audit_hash: str,
    ) -> Self:
        if factory_seal is not _PROMOTION_EVIDENCE_RECEIPT_SEAL:
            raise PromotionEvidenceAuthorityError(
                "promotion_evidence_receipt_factory_required"
            )
        _validate_sources(
            evidence,
            research_run_hash=research_run_hash,
            research_scorecard_hash=research_scorecard_hash,
            registry_snapshot_hash=registry_snapshot_hash,
            testnet_audit_hash=testnet_audit_hash,
        )
        receipt = object.__new__(cls)
        for name, value in (
            ("evidence", evidence),
            ("evidence_hash", evidence.content_hash),
            ("research_run_hash", research_run_hash),
            ("research_scorecard_hash", research_scorecard_hash),
            ("registry_snapshot_hash", registry_snapshot_hash),
            ("testnet_audit_hash", testnet_audit_hash),
            ("_issuer_seal", issuer_seal),
        ):
            object.__setattr__(receipt, name, value)
        return receipt


class PromotionEvidenceIssuer:
    """Trusted research/testnet assembler side of one receipt pair."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, issuer_seal: object) -> None:
        self._issuer_seal = issuer_seal

    def issue_automated(
        self,
        evidence: AutomatedPromotionEvidence,
        *,
        research_run_hash: str,
        research_scorecard_hash: str,
        registry_snapshot_hash: str,
        testnet_audit_hash: str,
    ) -> PromotionEvidenceReceipt:
        return PromotionEvidenceReceipt._mint(
            factory_seal=_PROMOTION_EVIDENCE_RECEIPT_SEAL,
            issuer_seal=self._issuer_seal,
            evidence=evidence,
            research_run_hash=research_run_hash,
            research_scorecard_hash=research_scorecard_hash,
            registry_snapshot_hash=registry_snapshot_hash,
            testnet_audit_hash=testnet_audit_hash,
        )


class PromotionEvidenceVerifier:
    """Promotion-service side paired to exactly one trusted assembler."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, issuer_seal: object) -> None:
        self._issuer_seal = issuer_seal

    def verify_automated(
        self,
        receipt: object,
    ) -> AutomatedPromotionEvidence:
        if (
            type(receipt) is not PromotionEvidenceReceipt
            or getattr(receipt, "_issuer_seal", None) is not self._issuer_seal
            or not isinstance(receipt.evidence, AutomatedPromotionEvidence)
            or receipt.evidence_hash != receipt.evidence.content_hash
        ):
            raise PromotionEvidenceAuthorityError(
                "trusted_promotion_evidence_receipt_required"
            )
        _validate_sources(
            receipt.evidence,
            research_run_hash=receipt.research_run_hash,
            research_scorecard_hash=receipt.research_scorecard_hash,
            registry_snapshot_hash=receipt.registry_snapshot_hash,
            testnet_audit_hash=receipt.testnet_audit_hash,
        )
        return receipt.evidence


@dataclass(frozen=True, slots=True)
class PromotionEvidenceAuthorityPair:
    issuer: PromotionEvidenceIssuer
    verifier: PromotionEvidenceVerifier


def create_promotion_evidence_authority_pair() -> PromotionEvidenceAuthorityPair:
    """Create a composition-scoped issuer/verifier pair."""
    issuer_seal = object()
    return PromotionEvidenceAuthorityPair(
        issuer=PromotionEvidenceIssuer(issuer_seal),
        verifier=PromotionEvidenceVerifier(issuer_seal),
    )


def _validate_sources(
    evidence: AutomatedPromotionEvidence,
    *,
    research_run_hash: str,
    research_scorecard_hash: str,
    registry_snapshot_hash: str,
    testnet_audit_hash: str,
) -> None:
    if not isinstance(evidence, AutomatedPromotionEvidence):
        raise PromotionEvidenceAuthorityError(
            "authoritative_automated_evidence_required"
        )
    values = (
        research_run_hash,
        research_scorecard_hash,
        registry_snapshot_hash,
        testnet_audit_hash,
    )
    if any(not is_canonical_sha256_reference(value) for value in values):
        raise PromotionEvidenceAuthorityError(
            "canonical_promotion_source_refs_required"
        )
    if (
        research_scorecard_hash != evidence.hashes.scorecard_hash
        or registry_snapshot_hash != evidence.hashes.registry_hash
    ):
        raise PromotionEvidenceAuthorityError(
            "promotion_source_binding_mismatch"
        )
