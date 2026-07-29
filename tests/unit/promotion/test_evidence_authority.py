"""Exact source-graph bindings for authoritative promotion evidence receipts."""

from dataclasses import replace
from decimal import Decimal

import pytest

from money_pipe.promotion.authority import (
    PromotionEvidenceAuthorityError,
    ResearchSourceReceipt,
    TestnetAuditReceipt as PromotionTestnetAuditReceipt,
    create_promotion_evidence_authority_pair,
    create_research_source_authority_pair,
    create_testnet_audit_authority_pair,
)
from money_pipe.promotion.evidence import (
    AutomatedPromotionEvidence,
    EvidenceHashes,
    HoldoutEvidence,
    RegistryEvidence,
    SafetyIncidentCounts,
    TestnetEvidence as PromotionTestnetEvidence,
)

pytestmark = pytest.mark.unit


def _hash(marker: str) -> str:
    return f"sha256:{marker * 64}"


def _evidence() -> AutomatedPromotionEvidence:
    return AutomatedPromotionEvidence(
        hashes=EvidenceHashes(
            dataset_hash=_hash("1"),
            strategy_hash=_hash("2"),
            risk_policy_hash=_hash("3"),
            backtest_hash=_hash("4"),
            score_formula_hash=_hash("5"),
            scorecard_hash=_hash("6"),
            promotion_policy_hash=_hash("7"),
            registry_hash=_hash("8"),
        ),
        positive_folds=8,
        total_folds=10,
        dsr_probability=Decimal("0.96"),
        pbo=Decimal("0.10"),
        frozen_score=Decimal("85"),
        holdout=HoldoutEvidence(
            calendar_days=365,
            completed_trades=40,
            base_net_return=Decimal("0.10"),
            stress_net_returns=(
                Decimal("0.08"),
                Decimal("0.07"),
                Decimal("0.06"),
                Decimal("0.05"),
            ),
            profit_factor=Decimal("1.50"),
            sharpe=Decimal("1.20"),
            max_drawdown=Decimal("0.10"),
            liquidation_count=0,
            adl_count=0,
        ),
        registry=RegistryEvidence(True, True, True, True, True),
        testnet=PromotionTestnetEvidence(
            calendar_days=30,
            completed_count=30,
            net_return=Decimal("0.02"),
            safety=SafetyIncidentCounts(),
            execution_attestation_id=_hash("9"),
            live_epoch=4,
            risk_policy_epoch=2,
            audit_hash=_hash("a"),
        ),
    )


def _authorities():
    research = create_research_source_authority_pair()
    testnet = create_testnet_audit_authority_pair()
    promotion = create_promotion_evidence_authority_pair(
        research_source_verifier=research.verifier,
        testnet_audit_verifier=testnet.verifier,
    )
    return research, testnet, promotion


def _source_receipts(
    evidence: AutomatedPromotionEvidence,
    research_authority,
    testnet_authority,
    **overrides: str,
) -> dict[str, object | None]:
    research_values = {
        "dataset_hash": evidence.hashes.dataset_hash,
        "strategy_hash": evidence.hashes.strategy_hash,
        "risk_policy_hash": evidence.hashes.risk_policy_hash,
        "research_run_hash": evidence.hashes.backtest_hash,
        "research_scorecard_hash": evidence.hashes.scorecard_hash,
        "registry_snapshot_hash": evidence.hashes.registry_hash,
    }
    for name in tuple(research_values):
        if name in overrides:
            research_values[name] = overrides[name]
    audit_hash = overrides.get(
        "testnet_audit_hash",
        None if evidence.testnet is None else evidence.testnet.audit_hash,
    )
    return {
        "research_source": research_authority.issuer.issue(
            **research_values,
        ),
        "testnet_audit": (
            None
            if audit_hash is None
            else testnet_authority.issuer.issue(audit_hash=audit_hash)
        ),
    }


def test_receipt_binds_the_complete_promotion_source_graph() -> None:
    research, testnet, authority = _authorities()
    evidence = _evidence()

    receipt = authority.issuer.issue_automated(
        evidence,
        **_source_receipts(evidence, research, testnet),
    )

    assert receipt.dataset_hash == evidence.hashes.dataset_hash
    assert receipt.strategy_hash == evidence.hashes.strategy_hash
    assert receipt.risk_policy_hash == evidence.hashes.risk_policy_hash
    assert receipt.research_run_hash == evidence.hashes.backtest_hash
    assert receipt.research_scorecard_hash == evidence.hashes.scorecard_hash
    assert receipt.registry_snapshot_hash == evidence.hashes.registry_hash
    assert receipt.testnet_audit_hash == evidence.testnet.audit_hash
    assert authority.verifier.verify_automated(receipt) is evidence


@pytest.mark.parametrize(
    ("source_name", "value"),
    [
        ("dataset_hash", _hash("b")),
        ("strategy_hash", _hash("c")),
        ("risk_policy_hash", _hash("d")),
        ("research_run_hash", _hash("b")),
        ("research_scorecard_hash", _hash("c")),
        ("registry_snapshot_hash", _hash("d")),
        ("testnet_audit_hash", _hash("e")),
    ],
)
def test_each_mismatched_source_ref_is_rejected(
    source_name: str,
    value: str,
) -> None:
    research, testnet, authority = _authorities()
    evidence = _evidence()

    with pytest.raises(
        PromotionEvidenceAuthorityError,
        match="promotion_source_binding_mismatch",
    ):
        authority.issuer.issue_automated(
            evidence,
            **_source_receipts(
                evidence,
                research,
                testnet,
                **{source_name: value},
            ),
        )


@pytest.mark.parametrize("testnet_present", [True, False])
def test_testnet_and_audit_ref_presence_must_match(
    testnet_present: bool,
) -> None:
    research, testnet, authority = _authorities()
    evidence = _evidence()
    if not testnet_present:
        evidence = replace(evidence, testnet=None)
    sources = _source_receipts(
        evidence,
        research,
        testnet,
    )
    sources["testnet_audit"] = (
        None
        if testnet_present
        else testnet.issuer.issue(audit_hash=_hash("a"))
    )

    with pytest.raises(
        PromotionEvidenceAuthorityError,
        match="promotion_source_binding_mismatch",
    ):
        authority.issuer.issue_automated(evidence, **sources)


def test_testnet_absence_is_bound_to_an_explicit_absent_audit_ref() -> None:
    research, testnet, authority = _authorities()
    evidence = replace(_evidence(), testnet=None)

    receipt = authority.issuer.issue_automated(
        evidence,
        **_source_receipts(evidence, research, testnet),
    )

    assert receipt.testnet_audit_hash is None
    assert authority.verifier.verify_automated(receipt) is evidence


def test_foreign_authority_cannot_verify_an_equivalent_receipt() -> None:
    research, testnet, trusted = _authorities()
    foreign = create_promotion_evidence_authority_pair(
        research_source_verifier=research.verifier,
        testnet_audit_verifier=testnet.verifier,
    )
    evidence = _evidence()
    receipt = foreign.issuer.issue_automated(
        evidence,
        **_source_receipts(evidence, research, testnet),
    )

    with pytest.raises(
        PromotionEvidenceAuthorityError,
        match="trusted_promotion_evidence_receipt_required",
    ):
        trusted.verifier.verify_automated(receipt)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("research_run_hash", _hash("b")),
        ("testnet_audit_hash", _hash("c")),
    ],
)
def test_tampered_receipt_source_ref_fails_reverification(
    field_name: str,
    value: str,
) -> None:
    research, testnet, authority = _authorities()
    evidence = _evidence()
    sources = _source_receipts(evidence, research, testnet)
    receipt = authority.issuer.issue_automated(
        evidence,
        **sources,
    )
    object.__setattr__(receipt, field_name, value)

    with pytest.raises(
        PromotionEvidenceAuthorityError,
        match="trusted_promotion_evidence_receipt_required",
    ):
        authority.verifier.verify_automated(receipt)


@pytest.mark.parametrize("source_kind", ["research", "testnet"])
def test_aligned_post_issue_tamper_cannot_rewrite_the_source_graph(
    source_kind: str,
) -> None:
    research, testnet, authority = _authorities()
    evidence = _evidence()
    receipt = authority.issuer.issue_automated(
        evidence,
        **_source_receipts(evidence, research, testnet),
    )
    if source_kind == "research":
        changed = replace(
            evidence,
            hashes=replace(evidence.hashes, backtest_hash=_hash("b")),
        )
        object.__setattr__(receipt, "research_run_hash", _hash("b"))
    else:
        assert evidence.testnet is not None
        changed = replace(
            evidence,
            testnet=replace(evidence.testnet, audit_hash=_hash("b")),
        )
        object.__setattr__(receipt, "testnet_audit_hash", _hash("b"))
    object.__setattr__(receipt, "evidence", changed)
    object.__setattr__(receipt, "evidence_hash", changed.content_hash)

    with pytest.raises(
        PromotionEvidenceAuthorityError,
        match="trusted_promotion_evidence_receipt_required",
    ):
        authority.verifier.verify_automated(receipt)


@pytest.mark.parametrize("source_kind", ["research", "testnet"])
def test_foreign_source_receipt_cannot_enter_the_trusted_assembler(
    source_kind: str,
) -> None:
    research, testnet, authority = _authorities()
    foreign_research = create_research_source_authority_pair()
    foreign_testnet = create_testnet_audit_authority_pair()
    evidence = _evidence()
    sources = _source_receipts(evidence, research, testnet)
    if source_kind == "research":
        sources["research_source"] = _source_receipts(
            evidence,
            foreign_research,
            testnet,
        )["research_source"]
        expected = "trusted_research_source_receipt_required"
    else:
        sources["testnet_audit"] = foreign_testnet.issuer.issue(
            audit_hash=evidence.testnet.audit_hash,
        )
        expected = "trusted_testnet_audit_receipt_required"

    with pytest.raises(PromotionEvidenceAuthorityError, match=expected):
        authority.issuer.issue_automated(evidence, **sources)


@pytest.mark.parametrize("source_kind", ["research", "testnet"])
def test_tampered_source_receipt_cannot_enter_the_trusted_assembler(
    source_kind: str,
) -> None:
    research, testnet, authority = _authorities()
    evidence = _evidence()
    sources = _source_receipts(evidence, research, testnet)
    if source_kind == "research":
        source = sources["research_source"]
        assert source is not None
        object.__setattr__(source, "research_run_hash", _hash("b"))
        expected = "trusted_research_source_receipt_required"
    else:
        source = sources["testnet_audit"]
        assert source is not None
        object.__setattr__(source, "audit_hash", _hash("b"))
        expected = "trusted_testnet_audit_receipt_required"

    with pytest.raises(PromotionEvidenceAuthorityError, match=expected):
        authority.issuer.issue_automated(evidence, **sources)


def test_source_receipts_cannot_be_caller_constructed() -> None:
    with pytest.raises(
        PromotionEvidenceAuthorityError,
        match="research_source_receipt_factory_required",
    ):
        ResearchSourceReceipt(
            dataset_hash=_hash("0"),
            strategy_hash=_hash("1"),
            risk_policy_hash=_hash("2"),
            research_run_hash=_hash("1"),
            research_scorecard_hash=_hash("2"),
            registry_snapshot_hash=_hash("3"),
        )
    with pytest.raises(
        PromotionEvidenceAuthorityError,
        match="testnet_audit_receipt_factory_required",
    ):
        PromotionTestnetAuditReceipt(audit_hash=_hash("4"))


def test_promotion_assembler_requires_both_trusted_source_verifiers() -> None:
    with pytest.raises(
        PromotionEvidenceAuthorityError,
        match="promotion_source_verifiers_required",
    ):
        create_promotion_evidence_authority_pair()  # type: ignore[call-arg]


def test_testnet_audit_hash_must_be_canonical() -> None:
    evidence = _evidence()
    assert evidence.testnet is not None

    with pytest.raises(ValueError, match="canonical_sha256_reference_required"):
        replace(evidence.testnet, audit_hash="caller-reported-audit")


def test_testnet_audit_hash_is_part_of_the_evidence_content_hash() -> None:
    evidence = _evidence()
    assert evidence.testnet is not None
    changed = replace(
        evidence,
        testnet=replace(evidence.testnet, audit_hash=_hash("f")),
    )

    assert changed.content_hash != evidence.content_hash
