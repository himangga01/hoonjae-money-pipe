"""Append-only audit and tombstone chains detect every tested mutation."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.audit.chain import AuditChain, AuditIntegrityError, TombstoneCatalog
from money_pipe.audit.models import AuditEventDraft, AuditModelError, TombstoneDraft

T0 = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64
INTENT_REF = "intent:018f1e2d-3c4b-7a69-8f01-23456789abcd"
PAYLOAD_REF = "payload:018f1e2d-3c4b-7a69-8f01-23456789abce"


def draft(
    *, event_type: str, occurred_at: datetime, parents: tuple[str, ...] = ()
) -> AuditEventDraft:
    return AuditEventDraft(
        event_type=event_type,
        entity_ref=INTENT_REF,
        redacted_payload_ref=PAYLOAD_REF,
        source_hash=HASH_A,
        causal_parent_refs=parents,
        evidence_refs=(HASH_B,),
        occurred_at=occurred_at,
    )


def test_append_builds_a_verifiable_ordered_hash_chain() -> None:
    chain = AuditChain()

    first = chain.append(draft(event_type="signal.redacted", occurred_at=T0), recorded_at=T0)
    second = chain.append(
        draft(
            event_type="intent.validated",
            occurred_at=T0 + timedelta(seconds=1),
            parents=(first.event_hash,),
        ),
        recorded_at=T0 + timedelta(seconds=2),
    )

    chain.verify()
    assert first.sequence == 1
    assert second.sequence == 2
    assert second.previous_hash == first.event_hash
    assert chain.head == second.event_hash
    assert chain.events == (first, second)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda events: [replace(events[0], event_type="intent.confirmed"), events[1]],
        lambda events: [events[1], events[0]],
        lambda events: [events[1]],
        lambda events: [events[0], replace(events[1], previous_hash=HASH_B)],
        lambda events: [
            events[0],
            replace(events[1], entity_ref="user:" + str(123_000_000 + 456_789)),
        ],
    ],
)
def test_verify_rejects_content_reorder_drop_and_link_tampering(mutation: object) -> None:
    chain = AuditChain()
    first = chain.append(draft(event_type="signal.redacted", occurred_at=T0), recorded_at=T0)
    chain.append(
        draft(event_type="intent.validated", occurred_at=T0, parents=(first.event_hash,)),
        recorded_at=T0,
    )

    mutated = mutation(list(chain.events))  # type: ignore[operator]
    with pytest.raises(AuditIntegrityError):
        chain.verify(mutated)


def test_audit_event_contains_references_but_no_ttl_payload_body() -> None:
    secret = "secret-value-" + "S" * 24
    chain = AuditChain()

    event = chain.append(draft(event_type="signal.redacted", occurred_at=T0), recorded_at=T0)
    persistent = repr(asdict(event))

    assert secret not in persistent
    assert "redacted_payload_ref" in persistent
    assert "payload_body" not in persistent
    assert "raw_text" not in persistent


def test_tombstone_catalog_is_append_only_and_tamper_evident() -> None:
    catalog = TombstoneCatalog()
    first = catalog.append(
        TombstoneDraft(
            payload_ref=PAYLOAD_REF,
            payload_hash=HASH_A,
            deletion_reason="ttl_expired",
            deleted_at=T0,
        )
    )
    second = catalog.append(
        TombstoneDraft(
            payload_ref="payload:018f1e2d-3c4b-7a69-8f01-23456789abcf",
            payload_hash=HASH_B,
            deletion_reason="ttl_expired",
            deleted_at=T0 + timedelta(seconds=1),
        )
    )

    catalog.verify()
    assert second.previous_hash == first.tombstone_hash
    assert catalog.head == second.tombstone_hash

    mutated = [first, replace(second, deletion_reason="manual_delete")]
    with pytest.raises(AuditIntegrityError, match="tombstone_hash_mismatch"):
        catalog.verify(mutated)


def test_tombstone_catalog_rejects_duplicate_payload_reference() -> None:
    catalog = TombstoneCatalog()
    draft_value = TombstoneDraft(
        payload_ref=PAYLOAD_REF,
        payload_hash=HASH_A,
        deletion_reason="ttl_expired",
        deleted_at=T0,
    )
    catalog.append(draft_value)

    with pytest.raises(AuditIntegrityError, match="duplicate_tombstone"):
        catalog.append(draft_value)


def test_audit_reference_rejects_plain_numeric_user_identifier_without_reflection() -> None:
    plain_identifier = str(123_000_000 + 456_789)

    with pytest.raises(AuditModelError, match="safe_entity_ref_required") as raised:
        replace(
            draft(event_type="signal.redacted", occurred_at=T0),
            entity_ref=f"user:{plain_identifier}",
        )

    assert str(raised.value) == "safe_entity_ref_required"
    assert plain_identifier not in str(raised.value)


def test_tombstone_audit_append_does_not_mutate_prior_events() -> None:
    chain = AuditChain()
    original = chain.append(draft(event_type="signal.redacted", occurred_at=T0), recorded_at=T0)
    catalog = TombstoneCatalog()
    tombstone = catalog.append(
        TombstoneDraft(
            payload_ref=PAYLOAD_REF,
            payload_hash=HASH_A,
            deletion_reason="ttl_expired",
            deleted_at=T0 + timedelta(days=365),
        )
    )

    deletion_event = chain.append_tombstone(tombstone, recorded_at=tombstone.deleted_at)

    assert chain.events[0] is original
    assert deletion_event.event_type == "payload.tombstoned"
    assert deletion_event.entity_ref == PAYLOAD_REF
    assert deletion_event.evidence_refs == (tombstone.tombstone_hash, HASH_A)
    chain.verify()
    catalog.verify()
