"""End-to-end causal audit, WORM, retention, archive, and export lifecycle."""

from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.audit.anchor import (
    AnchorAction,
    AnchorCoordinator,
    InMemoryWormPort,
    WormAnchorError,
)
from money_pipe.audit.chain import AuditChain, TombstoneCatalog
from money_pipe.audit.emitter import CausalAuditEmitter
from money_pipe.audit.export import AuditExporter, MonthlyAuditArchiver
from money_pipe.audit.retention import (
    InMemoryPayloadRetentionStore,
    RetainedPayload,
    RetentionPolicyService,
    TtlRetentionWorker,
)
from money_pipe.reporting.audit import render_audit_summary

START = datetime(2026, 1, 1, tzinfo=UTC)
HASHES = tuple("sha256:" + (character * 64) for character in "abcdef")
ENTITY = "intent:" + ("1" * 64)
PAYLOAD_REF = "payload:" + ("2" * 64)


def _causal_chain(emitter: CausalAuditEmitter):
    event_types = (
        "signal.source_hashed",
        "signal.parsed",
        "signal.validated",
        "signal.confirmed",
        "risk.evaluated",
        "research.provenance_bound",
        "order.submitted",
        "order.filled",
        "order.reconciled",
        "strategy.promoted",
        "incident.latched",
    )
    parent = ()
    events = []
    for offset, event_type in enumerate(event_types):
        event = emitter.emit(
            event_type=event_type,
            entity_ref=ENTITY,
            redacted_payload_ref=PAYLOAD_REF if offset < 5 else None,
            source_hash=HASHES[0] if offset == 0 else None,
            causal_parent_refs=parent,
            evidence_refs=(HASHES[(offset % (len(HASHES) - 1)) + 1],),
            occurred_at=START + timedelta(seconds=offset),
            recorded_at=START + timedelta(seconds=offset, milliseconds=1),
        )
        events.append(event)
        parent = (event.event_hash,)
    return tuple(events)


@pytest.mark.integration
def test_causal_replay_retention_archive_export_and_self_audit() -> None:
    chain = AuditChain()
    catalog = TombstoneCatalog()
    emitter = CausalAuditEmitter(chain)
    events = _causal_chain(emitter)
    worm = InMemoryWormPort()
    anchors = AnchorCoordinator(chain=chain, tombstones=catalog, worm=worm)

    replay = emitter.replay_causal_path(events[-1].event_hash)
    assert tuple(event.event_type for event in replay) == tuple(
        event.event_type for event in events
    )
    chain.verify()

    live_permit = anchors.confirm_before(
        AnchorAction.LIVE_EXTERNAL_CHANGE,
        confirmed_at=START + timedelta(minutes=1),
    )
    anchors.require_current(live_permit, AnchorAction.LIVE_EXTERNAL_CHANGE)
    assert live_permit.audit_head == chain.head

    payloads = InMemoryPayloadRetentionStore()
    payloads.put(
        RetainedPayload(
            payload_ref=PAYLOAD_REF,
            payload_hash=HASHES[0],
            redacted_canonical_text="VVV/USDT secret=[REDACTED]",
            received_at=START,
            expires_at=START + timedelta(days=365),
            tombstoned_at=None,
        )
    )
    worker = TtlRetentionWorker(
        payloads=payloads,
        chain=chain,
        tombstones=catalog,
        anchors=anchors,
    )
    assert worker.expire_due(now=START + timedelta(days=364)) == ()
    deletions = worker.expire_due(now=START + timedelta(days=365))

    assert len(deletions) == 1
    assert payloads.get(PAYLOAD_REF).redacted_canonical_text is None
    assert payloads.get(PAYLOAD_REF).tombstoned_at == START + timedelta(days=365)
    assert catalog.tombstones[0].payload_ref == PAYLOAD_REF
    assert chain.events[-1].event_type == "payload.tombstoned"
    assert worm.confirmations[-1].action is AnchorAction.TTL_PAYLOAD_DELETE

    retention = RetentionPolicyService(emitter)
    retention.change_audit_retention(
        years=7,
        actor_ref="user:" + ("3" * 64),
        approval_hash=HASHES[2],
        occurred_at=START + timedelta(days=366),
    )
    exporter = AuditExporter(chain=chain, emitter=emitter)
    read = exporter.read_period(
        start=START,
        end=START + timedelta(days=367),
        actor_ref="user:" + ("3" * 64),
        occurred_at=START + timedelta(days=367),
    )
    exported = exporter.export_period(
        start=START,
        end=START + timedelta(days=368),
        actor_ref="user:" + ("3" * 64),
        occurred_at=START + timedelta(days=368),
    )
    archive = MonthlyAuditArchiver().build(
        events=read.events,
        tombstones=catalog.tombstones,
        period_start=START,
        period_end=START + timedelta(days=31),
        created_at=START + timedelta(days=32),
    )
    summary = render_audit_summary(exported)

    assert read.integrity_verified is True
    assert exported.integrity_verified is True
    assert exported.export_hash.startswith("sha256:")
    assert chain.events[-1].event_type == "audit.exported"
    assert archive.retained_until.year == 2033
    assert archive.payloads_included is False
    assert "VVV/USDT" not in repr(archive)
    assert "VVV/USDT" not in repr(exported)
    assert summary.startswith("감사 내보내기 검증 완료")
    assert {"audit.retention_changed", "audit.read", "audit.exported"} <= {
        event.event_type for event in chain.events
    }


class _FailingWorm:
    def confirm(self, _anchor):
        raise WormAnchorError("worm_unavailable")


@pytest.mark.integration
def test_ttl_payload_is_not_deleted_when_zero_loss_worm_confirmation_fails() -> None:
    chain = AuditChain()
    catalog = TombstoneCatalog()
    payloads = InMemoryPayloadRetentionStore()
    payloads.put(
        RetainedPayload(
            payload_ref=PAYLOAD_REF,
            payload_hash=HASHES[0],
            redacted_canonical_text="redacted",
            received_at=START,
            expires_at=START + timedelta(days=365),
            tombstoned_at=None,
        )
    )
    worker = TtlRetentionWorker(
        payloads=payloads,
        chain=chain,
        tombstones=catalog,
        anchors=AnchorCoordinator(chain=chain, tombstones=catalog, worm=_FailingWorm()),
    )

    with pytest.raises(WormAnchorError, match="worm_unavailable"):
        worker.expire_due(now=START + timedelta(days=365))

    assert payloads.get(PAYLOAD_REF).redacted_canonical_text == "redacted"
    assert catalog.tombstones == ()
    assert chain.events == ()


@pytest.mark.integration
def test_causal_emitter_rejects_unknown_parent_and_export_detects_mutation() -> None:
    chain = AuditChain()
    emitter = CausalAuditEmitter(chain)

    with pytest.raises(ValueError, match="causal_parent_not_found"):
        emitter.emit(
            event_type="signal.parsed",
            entity_ref=ENTITY,
            redacted_payload_ref=None,
            source_hash=None,
            causal_parent_refs=(HASHES[0],),
            evidence_refs=(),
            occurred_at=START,
            recorded_at=START,
        )
