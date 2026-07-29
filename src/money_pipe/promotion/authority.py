"""Opaque authority receipts joining research/testnet artifacts to promotion."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Final, Self

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.promotion.evidence import AutomatedPromotionEvidence

_PROMOTION_EVIDENCE_RECEIPT_SEAL: Final = object()
_RESEARCH_SOURCE_RECEIPT_SEAL: Final = object()
_TESTNET_AUDIT_RECEIPT_SEAL: Final = object()


class PromotionEvidenceAuthorityError(PermissionError):
    """Raw or issuer-mismatched evidence cannot enter promotion service."""


@dataclass(frozen=True, slots=True, init=False)
class ResearchSourceReceipt:
    """Trusted research run, scorecard, and registry source tuple."""

    dataset_hash: str
    strategy_hash: str
    risk_policy_hash: str
    research_run_hash: str
    research_scorecard_hash: str
    registry_snapshot_hash: str
    receipt_hash: str
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise PromotionEvidenceAuthorityError(
            "research_source_receipt_factory_required"
        )

    @classmethod
    def _mint(
        cls,
        *,
        factory_seal: object,
        issuer_seal: object,
        dataset_hash: str,
        strategy_hash: str,
        risk_policy_hash: str,
        research_run_hash: str,
        research_scorecard_hash: str,
        registry_snapshot_hash: str,
    ) -> Self:
        if factory_seal is not _RESEARCH_SOURCE_RECEIPT_SEAL:
            raise PromotionEvidenceAuthorityError(
                "research_source_receipt_factory_required"
            )
        values = (
            dataset_hash,
            strategy_hash,
            risk_policy_hash,
            research_run_hash,
            research_scorecard_hash,
            registry_snapshot_hash,
        )
        if any(not is_canonical_sha256_reference(value) for value in values):
            raise PromotionEvidenceAuthorityError(
                "canonical_research_source_refs_required"
            )
        receipt = object.__new__(cls)
        for name, value in (
            ("dataset_hash", dataset_hash),
            ("strategy_hash", strategy_hash),
            ("risk_policy_hash", risk_policy_hash),
            ("research_run_hash", research_run_hash),
            ("research_scorecard_hash", research_scorecard_hash),
            ("registry_snapshot_hash", registry_snapshot_hash),
        ):
            object.__setattr__(receipt, name, value)
        object.__setattr__(
            receipt,
            "receipt_hash",
            _research_source_hash(receipt),
        )
        object.__setattr__(receipt, "_issuer_seal", issuer_seal)
        return receipt


class ResearchSourceIssuer:
    """Trusted research assembler side of one source-receipt pair."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, *, factory_seal: object, issuer_seal: object) -> None:
        if factory_seal is not _RESEARCH_SOURCE_RECEIPT_SEAL:
            raise PromotionEvidenceAuthorityError(
                "research_source_authority_factory_required"
            )
        self._issuer_seal = issuer_seal

    def issue(
        self,
        *,
        dataset_hash: str,
        strategy_hash: str,
        risk_policy_hash: str,
        research_run_hash: str,
        research_scorecard_hash: str,
        registry_snapshot_hash: str,
    ) -> ResearchSourceReceipt:
        return ResearchSourceReceipt._mint(
            factory_seal=_RESEARCH_SOURCE_RECEIPT_SEAL,
            issuer_seal=self._issuer_seal,
            dataset_hash=dataset_hash,
            strategy_hash=strategy_hash,
            risk_policy_hash=risk_policy_hash,
            research_run_hash=research_run_hash,
            research_scorecard_hash=research_scorecard_hash,
            registry_snapshot_hash=registry_snapshot_hash,
        )


class ResearchSourceVerifier:
    """Verify exact research-source provenance and content."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, *, factory_seal: object, issuer_seal: object) -> None:
        if factory_seal is not _RESEARCH_SOURCE_RECEIPT_SEAL:
            raise PromotionEvidenceAuthorityError(
                "research_source_authority_factory_required"
            )
        self._issuer_seal = issuer_seal

    def verify(self, receipt: object) -> ResearchSourceReceipt:
        if (
            type(receipt) is not ResearchSourceReceipt
            or getattr(receipt, "_issuer_seal", None) is not self._issuer_seal
        ):
            raise PromotionEvidenceAuthorityError(
                "trusted_research_source_receipt_required"
            )
        try:
            values = (
                receipt.dataset_hash,
                receipt.strategy_hash,
                receipt.risk_policy_hash,
                receipt.research_run_hash,
                receipt.research_scorecard_hash,
                receipt.registry_snapshot_hash,
                receipt.receipt_hash,
            )
            valid = (
                all(is_canonical_sha256_reference(value) for value in values)
                and receipt.receipt_hash == _research_source_hash(receipt)
            )
        except (AttributeError, TypeError, ValueError):
            valid = False
        if not valid:
            raise PromotionEvidenceAuthorityError(
                "trusted_research_source_receipt_required"
            )
        return receipt


@dataclass(frozen=True, slots=True)
class ResearchSourceAuthorityPair:
    issuer: ResearchSourceIssuer
    verifier: ResearchSourceVerifier


def create_research_source_authority_pair() -> ResearchSourceAuthorityPair:
    """Create one research producer/promotion assembler authority pair."""
    issuer_seal = object()
    return ResearchSourceAuthorityPair(
        issuer=ResearchSourceIssuer(
            factory_seal=_RESEARCH_SOURCE_RECEIPT_SEAL,
            issuer_seal=issuer_seal,
        ),
        verifier=ResearchSourceVerifier(
            factory_seal=_RESEARCH_SOURCE_RECEIPT_SEAL,
            issuer_seal=issuer_seal,
        ),
    )


@dataclass(frozen=True, slots=True, init=False)
class TestnetAuditReceipt:
    """Trusted immutable reference to one testnet audit artifact."""

    audit_hash: str
    receipt_hash: str
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise PromotionEvidenceAuthorityError(
            "testnet_audit_receipt_factory_required"
        )

    @classmethod
    def _mint(
        cls,
        *,
        factory_seal: object,
        issuer_seal: object,
        audit_hash: str,
    ) -> Self:
        if factory_seal is not _TESTNET_AUDIT_RECEIPT_SEAL:
            raise PromotionEvidenceAuthorityError(
                "testnet_audit_receipt_factory_required"
            )
        if not is_canonical_sha256_reference(audit_hash):
            raise PromotionEvidenceAuthorityError(
                "canonical_testnet_audit_ref_required"
            )
        receipt = object.__new__(cls)
        object.__setattr__(receipt, "audit_hash", audit_hash)
        object.__setattr__(
            receipt,
            "receipt_hash",
            _testnet_audit_source_hash(receipt),
        )
        object.__setattr__(receipt, "_issuer_seal", issuer_seal)
        return receipt


class TestnetAuditIssuer:
    """Trusted testnet audit producer side of one source-receipt pair."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, *, factory_seal: object, issuer_seal: object) -> None:
        if factory_seal is not _TESTNET_AUDIT_RECEIPT_SEAL:
            raise PromotionEvidenceAuthorityError(
                "testnet_audit_authority_factory_required"
            )
        self._issuer_seal = issuer_seal

    def issue(self, *, audit_hash: str) -> TestnetAuditReceipt:
        return TestnetAuditReceipt._mint(
            factory_seal=_TESTNET_AUDIT_RECEIPT_SEAL,
            issuer_seal=self._issuer_seal,
            audit_hash=audit_hash,
        )


class TestnetAuditVerifier:
    """Verify exact testnet-audit provenance and content."""

    __slots__ = ("_issuer_seal",)

    def __init__(self, *, factory_seal: object, issuer_seal: object) -> None:
        if factory_seal is not _TESTNET_AUDIT_RECEIPT_SEAL:
            raise PromotionEvidenceAuthorityError(
                "testnet_audit_authority_factory_required"
            )
        self._issuer_seal = issuer_seal

    def verify(self, receipt: object) -> TestnetAuditReceipt:
        if (
            type(receipt) is not TestnetAuditReceipt
            or getattr(receipt, "_issuer_seal", None) is not self._issuer_seal
        ):
            raise PromotionEvidenceAuthorityError(
                "trusted_testnet_audit_receipt_required"
            )
        try:
            valid = (
                is_canonical_sha256_reference(receipt.audit_hash)
                and is_canonical_sha256_reference(receipt.receipt_hash)
                and receipt.receipt_hash
                == _testnet_audit_source_hash(receipt)
            )
        except (AttributeError, TypeError, ValueError):
            valid = False
        if not valid:
            raise PromotionEvidenceAuthorityError(
                "trusted_testnet_audit_receipt_required"
            )
        return receipt


@dataclass(frozen=True, slots=True)
class TestnetAuditAuthorityPair:
    issuer: TestnetAuditIssuer
    verifier: TestnetAuditVerifier


def create_testnet_audit_authority_pair() -> TestnetAuditAuthorityPair:
    """Create one testnet-audit producer/promotion assembler authority pair."""
    issuer_seal = object()
    return TestnetAuditAuthorityPair(
        issuer=TestnetAuditIssuer(
            factory_seal=_TESTNET_AUDIT_RECEIPT_SEAL,
            issuer_seal=issuer_seal,
        ),
        verifier=TestnetAuditVerifier(
            factory_seal=_TESTNET_AUDIT_RECEIPT_SEAL,
            issuer_seal=issuer_seal,
        ),
    )


@dataclass(frozen=True, slots=True, init=False)
class PromotionEvidenceReceipt:
    """Issuer-sealed evidence bound to authoritative research and testnet refs."""

    evidence: AutomatedPromotionEvidence
    evidence_hash: str
    dataset_hash: str
    strategy_hash: str
    risk_policy_hash: str
    research_run_hash: str
    research_scorecard_hash: str
    registry_snapshot_hash: str
    testnet_audit_hash: str | None
    receipt_hash: str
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
        dataset_hash: str,
        strategy_hash: str,
        risk_policy_hash: str,
        research_run_hash: str,
        research_scorecard_hash: str,
        registry_snapshot_hash: str,
        testnet_audit_hash: str | None,
    ) -> Self:
        if factory_seal is not _PROMOTION_EVIDENCE_RECEIPT_SEAL:
            raise PromotionEvidenceAuthorityError(
                "promotion_evidence_receipt_factory_required"
            )
        _validate_sources(
            evidence,
            dataset_hash=dataset_hash,
            strategy_hash=strategy_hash,
            risk_policy_hash=risk_policy_hash,
            research_run_hash=research_run_hash,
            research_scorecard_hash=research_scorecard_hash,
            registry_snapshot_hash=registry_snapshot_hash,
            testnet_audit_hash=testnet_audit_hash,
        )
        receipt = object.__new__(cls)
        for name, value in (
            ("evidence", evidence),
            ("evidence_hash", evidence.content_hash),
            ("dataset_hash", dataset_hash),
            ("strategy_hash", strategy_hash),
            ("risk_policy_hash", risk_policy_hash),
            ("research_run_hash", research_run_hash),
            ("research_scorecard_hash", research_scorecard_hash),
            ("registry_snapshot_hash", registry_snapshot_hash),
            ("testnet_audit_hash", testnet_audit_hash),
            ("_issuer_seal", issuer_seal),
        ):
            object.__setattr__(receipt, name, value)
        object.__setattr__(
            receipt,
            "receipt_hash",
            _promotion_evidence_receipt_hash(receipt),
        )
        return receipt


class PromotionEvidenceIssuer:
    """Trusted research/testnet assembler side of one receipt pair."""

    __slots__ = (
        "_issuer_seal",
        "_research_source_verifier",
        "_testnet_audit_verifier",
    )

    def __init__(
        self,
        issuer_seal: object,
        *,
        research_source_verifier: ResearchSourceVerifier,
        testnet_audit_verifier: TestnetAuditVerifier,
    ) -> None:
        self._issuer_seal = issuer_seal
        self._research_source_verifier = research_source_verifier
        self._testnet_audit_verifier = testnet_audit_verifier

    def issue_automated(
        self,
        evidence: AutomatedPromotionEvidence,
        *,
        research_source: object,
        testnet_audit: object | None,
    ) -> PromotionEvidenceReceipt:
        research = self._research_source_verifier.verify(research_source)
        audit = (
            None
            if testnet_audit is None
            else self._testnet_audit_verifier.verify(testnet_audit)
        )
        return PromotionEvidenceReceipt._mint(
            factory_seal=_PROMOTION_EVIDENCE_RECEIPT_SEAL,
            issuer_seal=self._issuer_seal,
            evidence=evidence,
            dataset_hash=research.dataset_hash,
            strategy_hash=research.strategy_hash,
            risk_policy_hash=research.risk_policy_hash,
            research_run_hash=research.research_run_hash,
            research_scorecard_hash=research.research_scorecard_hash,
            registry_snapshot_hash=research.registry_snapshot_hash,
            testnet_audit_hash=(
                None if audit is None else audit.audit_hash
            ),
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
        ):
            raise PromotionEvidenceAuthorityError(
                "trusted_promotion_evidence_receipt_required"
            )
        try:
            valid = (
                receipt.evidence_hash == receipt.evidence.content_hash
                and is_canonical_sha256_reference(receipt.receipt_hash)
                and receipt.receipt_hash
                == _promotion_evidence_receipt_hash(receipt)
            )
        except (AttributeError, TypeError, ValueError):
            valid = False
        if not valid:
            raise PromotionEvidenceAuthorityError(
                "trusted_promotion_evidence_receipt_required"
            )
        _validate_sources(
            receipt.evidence,
            dataset_hash=receipt.dataset_hash,
            strategy_hash=receipt.strategy_hash,
            risk_policy_hash=receipt.risk_policy_hash,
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


def create_promotion_evidence_authority_pair(
    *,
    research_source_verifier: ResearchSourceVerifier | None = None,
    testnet_audit_verifier: TestnetAuditVerifier | None = None,
) -> PromotionEvidenceAuthorityPair:
    """Create a composition-scoped issuer/verifier pair."""
    if (
        not isinstance(research_source_verifier, ResearchSourceVerifier)
        or not isinstance(testnet_audit_verifier, TestnetAuditVerifier)
    ):
        raise PromotionEvidenceAuthorityError(
            "promotion_source_verifiers_required"
        )
    issuer_seal = object()
    return PromotionEvidenceAuthorityPair(
        issuer=PromotionEvidenceIssuer(
            issuer_seal,
            research_source_verifier=research_source_verifier,
            testnet_audit_verifier=testnet_audit_verifier,
        ),
        verifier=PromotionEvidenceVerifier(issuer_seal),
    )


def _research_source_hash(receipt: ResearchSourceReceipt) -> str:
    canonical = json.dumps(
        (
            "PROMOTION_RESEARCH_SOURCE_V1",
            receipt.dataset_hash,
            receipt.strategy_hash,
            receipt.risk_policy_hash,
            receipt.research_run_hash,
            receipt.research_scorecard_hash,
            receipt.registry_snapshot_hash,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _promotion_evidence_receipt_hash(
    receipt: PromotionEvidenceReceipt,
) -> str:
    canonical = json.dumps(
        (
            "PROMOTION_EVIDENCE_RECEIPT_V1",
            receipt.evidence_hash,
            receipt.dataset_hash,
            receipt.strategy_hash,
            receipt.risk_policy_hash,
            receipt.research_run_hash,
            receipt.research_scorecard_hash,
            receipt.registry_snapshot_hash,
            receipt.testnet_audit_hash,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _testnet_audit_source_hash(receipt: TestnetAuditReceipt) -> str:
    canonical = json.dumps(
        (
            "PROMOTION_TESTNET_AUDIT_SOURCE_V1",
            receipt.audit_hash,
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _validate_sources(
    evidence: AutomatedPromotionEvidence,
    *,
    dataset_hash: str,
    strategy_hash: str,
    risk_policy_hash: str,
    research_run_hash: str,
    research_scorecard_hash: str,
    registry_snapshot_hash: str,
    testnet_audit_hash: str | None,
) -> None:
    if not isinstance(evidence, AutomatedPromotionEvidence):
        raise PromotionEvidenceAuthorityError(
            "authoritative_automated_evidence_required"
        )
    values = (
        dataset_hash,
        strategy_hash,
        risk_policy_hash,
        research_run_hash,
        research_scorecard_hash,
        registry_snapshot_hash,
    )
    if any(not is_canonical_sha256_reference(value) for value in values):
        raise PromotionEvidenceAuthorityError(
            "canonical_promotion_source_refs_required"
        )
    if (
        testnet_audit_hash is not None
        and not is_canonical_sha256_reference(testnet_audit_hash)
    ):
        raise PromotionEvidenceAuthorityError(
            "canonical_promotion_source_refs_required"
        )
    if (
        dataset_hash != evidence.hashes.dataset_hash
        or strategy_hash != evidence.hashes.strategy_hash
        or risk_policy_hash != evidence.hashes.risk_policy_hash
        or research_run_hash != evidence.hashes.backtest_hash
        or research_scorecard_hash != evidence.hashes.scorecard_hash
        or registry_snapshot_hash != evidence.hashes.registry_hash
        or (
            evidence.testnet is None
            and testnet_audit_hash is not None
        )
        or (
            evidence.testnet is not None
            and testnet_audit_hash != evidence.testnet.audit_hash
        )
    ):
        raise PromotionEvidenceAuthorityError(
            "promotion_source_binding_mismatch"
        )
