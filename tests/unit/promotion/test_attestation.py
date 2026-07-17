"""Execution artifact tuple and live-epoch binding tests."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from money_pipe.promotion.attestation import (
    AttestationTracker,
    ExecutionArtifactTuple,
)
from money_pipe.promotion.live_lock import LiveLock, LiveState
from money_pipe.promotion.state import InMemoryPromotionStateStore

HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"
HASH_C = f"sha256:{'c' * 64}"
HASH_D = f"sha256:{'d' * 64}"


def _artifact_tuple() -> ExecutionArtifactTuple:
    return ExecutionArtifactTuple(
        build_hash=HASH_A,
        gate_adapter_contract_version="gate-contract-v1",
        db_schema_revision="schema-v1",
        risk_policy_hash=HASH_B,
        environment="testnet",
        hashed_subaccount=HASH_C,
    )


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("build_hash", HASH_D),
        ("gate_adapter_contract_version", "gate-contract-v2"),
        ("db_schema_revision", "schema-v2"),
        ("risk_policy_hash", HASH_D),
        ("environment", "live"),
        ("hashed_subaccount", HASH_D),
    ],
)
def test_artifact_tuple_change_increments_epoch_and_relocks_live(
    field: str,
    replacement: str,
) -> None:
    store = InMemoryPromotionStateStore.candidate(live_epoch=7)
    lock = LiveLock.from_state_store(store)
    tracker = AttestationTracker(lock)
    tracker.observe(_artifact_tuple())

    decision = tracker.observe(replace(_artifact_tuple(), **{field: replacement}))

    assert decision.changed is True
    assert decision.attestation.live_epoch == 8
    assert lock.live_epoch == 8
    assert lock.state is LiveState.LOCKED
    assert lock.reason_code == "execution_attestation_changed"


def test_unchanged_artifact_tuple_preserves_epoch_and_candidate_state() -> None:
    store = InMemoryPromotionStateStore.candidate(live_epoch=4)
    lock = LiveLock.from_state_store(store)
    tracker = AttestationTracker(lock)
    first = tracker.observe(_artifact_tuple())

    second = tracker.observe(_artifact_tuple())

    assert first.attestation.attestation_id == second.attestation.attestation_id
    assert second.changed is False
    assert lock.live_epoch == 4
    assert lock.state is LiveState.CANDIDATE


def test_attestation_identifier_is_deterministic_for_the_canonical_tuple() -> None:
    first_lock = LiveLock.from_state_store(InMemoryPromotionStateStore.locked(live_epoch=2))
    second_lock = LiveLock.from_state_store(InMemoryPromotionStateStore.locked(live_epoch=2))

    first = AttestationTracker(first_lock).observe(_artifact_tuple()).attestation
    second = AttestationTracker(second_lock).observe(_artifact_tuple()).attestation

    assert first.attestation_id == second.attestation_id
    assert first.attestation_id.startswith("sha256:")


def test_same_tuple_rebinds_to_a_new_epoch_after_an_independent_relock() -> None:
    store = InMemoryPromotionStateStore.locked(live_epoch=2)
    lock = LiveLock.from_state_store(store)
    tracker = AttestationTracker(lock)
    tracker.observe(_artifact_tuple())
    lock.relock("independent_relock")

    decision = tracker.observe(_artifact_tuple())

    assert tracker.current == decision.attestation
    assert decision.changed is False
    assert decision.attestation.live_epoch == 3


def test_recreated_tracker_detects_tuple_change_from_live_lock_binding() -> None:
    state_store = InMemoryPromotionStateStore.candidate(live_epoch=5)
    initial_lock = LiveLock.from_state_store(state_store)
    AttestationTracker(initial_lock).observe(_artifact_tuple())

    restarted_lock = LiveLock.from_state_store(state_store)
    restarted_tracker = AttestationTracker(restarted_lock)
    decision = restarted_tracker.observe(replace(_artifact_tuple(), build_hash=HASH_D))

    assert decision.changed is True
    assert decision.attestation.live_epoch == 6
    assert restarted_lock.state is LiveState.LOCKED


def test_recreated_tracker_reads_the_durable_live_epoch() -> None:
    state_store = InMemoryPromotionStateStore.locked(live_epoch=5)
    initial_lock = LiveLock.from_state_store(state_store)
    AttestationTracker(initial_lock).observe(_artifact_tuple())
    initial_lock.relock("independent_relock")

    restarted_lock = LiveLock.from_state_store(state_store)
    decision = AttestationTracker(restarted_lock).observe(_artifact_tuple())

    assert restarted_lock.live_epoch == 6
    assert decision.attestation.live_epoch == 6


def test_concurrent_tuple_changes_increment_the_durable_epoch_once_each() -> None:
    state_store = InMemoryPromotionStateStore.candidate(live_epoch=5)
    AttestationTracker(LiveLock.from_state_store(state_store)).observe(_artifact_tuple())
    locks = (
        LiveLock.from_state_store(state_store),
        LiveLock.from_state_store(state_store),
    )
    trackers = tuple(AttestationTracker(lock) for lock in locks)
    changes = (
        replace(_artifact_tuple(), build_hash=HASH_D),
        replace(_artifact_tuple(), risk_policy_hash=HASH_D),
    )
    start = Barrier(2)

    def observe(tracker: AttestationTracker, artifacts: ExecutionArtifactTuple) -> int:
        start.wait(timeout=5)
        return tracker.observe(artifacts).attestation.live_epoch

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(observe, tracker, artifacts)
            for tracker, artifacts in zip(trackers, changes, strict=True)
        ]

    assert sorted(future.result() for future in futures) == [6, 7]
    assert all(tracker.current is not None for tracker in trackers)
    assert all(tracker.current.live_epoch == 7 for tracker in trackers if tracker.current)
    assert all(lock.state is LiveState.LOCKED for lock in locks)


@pytest.mark.parametrize("field", ["build_hash", "risk_policy_hash", "hashed_subaccount"])
def test_attestation_tuple_rejects_non_canonical_hash_references(field: str) -> None:
    with pytest.raises(ValueError, match="canonical_sha256_reference_required"):
        replace(_artifact_tuple(), **{field: "sha256:not-a-canonical-digest"})
