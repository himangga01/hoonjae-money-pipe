"""Database outage, storage, replica, restore, and audit-gap boundaries."""

from dataclasses import replace

import pytest

from money_pipe.persistence.resilience import (
    AuditGapLatchStore,
    DatabaseBoundaryMonitor,
    DatabaseBoundaryObservation,
    DatabaseBoundaryState,
    InMemoryAuditGapLatchStore,
    StorageFullError,
    guarded_commit,
)


def _healthy() -> DatabaseBoundaryObservation:
    return DatabaseBoundaryObservation(
        primary_available=True,
        write_probe_succeeded=True,
        storage_free_bytes=10_000,
        minimum_storage_free_bytes=1_000,
        replica_lag_seconds=1,
        maximum_replica_lag_seconds=5,
        restore_in_progress=False,
        worm_anchor_matches=True,
        tombstone_catalog_matches=True,
    )


def _monitor(
    latch_store: AuditGapLatchStore | None = None,
) -> DatabaseBoundaryMonitor:
    return DatabaseBoundaryMonitor(
        latch_store=latch_store or InMemoryAuditGapLatchStore()
    )


@pytest.mark.chaos
@pytest.mark.parametrize(
    ("mutation", "state"),
    [
        ({"primary_available": False}, DatabaseBoundaryState.DATABASE_UNAVAILABLE),
        ({"write_probe_succeeded": False}, DatabaseBoundaryState.DATABASE_UNAVAILABLE),
        ({"storage_free_bytes": 999}, DatabaseBoundaryState.STORAGE_EXHAUSTED),
        ({"replica_lag_seconds": 6}, DatabaseBoundaryState.STALE_REPLICA),
        ({"restore_in_progress": True}, DatabaseBoundaryState.RESTORE_LIVE_LOCKED),
        ({"worm_anchor_matches": False}, DatabaseBoundaryState.AUDIT_GAP),
        ({"tombstone_catalog_matches": False}, DatabaseBoundaryState.AUDIT_GAP),
    ],
)
def test_every_database_boundary_blocks_new_risk_and_never_unlocks_live(
    mutation: dict[str, object],
    state: DatabaseBoundaryState,
) -> None:
    decision = _monitor().observe(replace(_healthy(), **mutation))

    assert decision.state is state
    assert decision.allow_new_risk is False
    assert decision.live_authority_granted is False
    assert decision.live_state == "LOCKED"


@pytest.mark.chaos
def test_audit_gap_latch_survives_later_healthy_database_observation() -> None:
    monitor = _monitor()

    gap = monitor.observe(replace(_healthy(), worm_anchor_matches=False))
    later = monitor.observe(_healthy())

    assert gap.state is DatabaseBoundaryState.AUDIT_GAP
    assert later.state is DatabaseBoundaryState.AUDIT_GAP
    assert later.incident_user_closure_required is True
    assert later.allow_new_risk is False


@pytest.mark.chaos
def test_audit_gap_latch_survives_monitor_recreation() -> None:
    latch_store = InMemoryAuditGapLatchStore()

    first = _monitor(latch_store)
    first.observe(replace(_healthy(), worm_anchor_matches=False))
    restarted = _monitor(latch_store)

    later = restarted.observe(_healthy())

    assert later.state is DatabaseBoundaryState.AUDIT_GAP
    assert later.incident_user_closure_required is True
    assert later.allow_new_risk is False


def test_monitor_requires_an_explicit_latch_store() -> None:
    with pytest.raises(TypeError, match="audit_gap_latch_store_required"):
        DatabaseBoundaryMonitor(latch_store=None)


class _DiskFullTransaction:
    def __init__(self) -> None:
        self.external_actions = 0
        self.rollback_calls = 0

    def commit(self) -> None:
        raise StorageFullError("storage_full")

    def rollback(self) -> None:
        self.rollback_calls += 1


@pytest.mark.chaos
def test_disk_full_abstraction_rolls_back_without_external_side_effect() -> None:
    transaction = _DiskFullTransaction()

    result = guarded_commit(transaction)

    assert result.state is DatabaseBoundaryState.STORAGE_EXHAUSTED
    assert result.allow_new_risk is False
    assert transaction.rollback_calls == 1
    assert transaction.external_actions == 0


@pytest.mark.chaos
def test_healthy_observation_is_safe_for_testnet_work_but_not_live_authority() -> None:
    decision = _monitor().observe(_healthy())

    assert decision.state is DatabaseBoundaryState.HEALTHY
    assert decision.allow_new_risk is True
    assert decision.live_authority_granted is False
