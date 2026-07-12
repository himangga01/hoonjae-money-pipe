"""Execution artifact tuple and live-epoch binding tests."""

from dataclasses import replace

import pytest

from money_pipe.promotion.attestation import (
    AttestationTracker,
    ExecutionArtifactTuple,
    InMemoryAttestationStateStore,
)
from money_pipe.promotion.live_lock import LiveLock, LiveState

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
    lock = LiveLock.candidate_for_evidence_review(live_epoch=7)
    tracker = AttestationTracker(lock, InMemoryAttestationStateStore())
    tracker.observe(_artifact_tuple())

    decision = tracker.observe(replace(_artifact_tuple(), **{field: replacement}))

    assert decision.changed is True
    assert decision.attestation.live_epoch == 8
    assert lock.live_epoch == 8
    assert lock.state is LiveState.LOCKED
    assert lock.reason_code == "execution_attestation_changed"


def test_unchanged_artifact_tuple_preserves_epoch_and_candidate_state() -> None:
    lock = LiveLock.candidate_for_evidence_review(live_epoch=4)
    tracker = AttestationTracker(lock, InMemoryAttestationStateStore())
    first = tracker.observe(_artifact_tuple())

    second = tracker.observe(_artifact_tuple())

    assert first.attestation.attestation_id == second.attestation.attestation_id
    assert second.changed is False
    assert lock.live_epoch == 4
    assert lock.state is LiveState.CANDIDATE


def test_attestation_identifier_is_deterministic_for_the_canonical_tuple() -> None:
    first_lock = LiveLock.locked(live_epoch=2)
    second_lock = LiveLock.locked(live_epoch=2)

    first = (
        AttestationTracker(
            first_lock,
            InMemoryAttestationStateStore(),
        )
        .observe(_artifact_tuple())
        .attestation
    )
    second = (
        AttestationTracker(
            second_lock,
            InMemoryAttestationStateStore(),
        )
        .observe(_artifact_tuple())
        .attestation
    )

    assert first.attestation_id == second.attestation_id
    assert first.attestation_id.startswith("sha256:")


def test_same_tuple_rebinds_to_a_new_epoch_after_an_independent_relock() -> None:
    lock = LiveLock.locked(live_epoch=2)
    tracker = AttestationTracker(lock, InMemoryAttestationStateStore())
    tracker.observe(_artifact_tuple())
    lock.relock("independent_relock")

    decision = tracker.observe(_artifact_tuple())

    assert tracker.current == decision.attestation
    assert decision.changed is False
    assert decision.attestation.live_epoch == 3


def test_recreated_tracker_detects_tuple_change_from_live_lock_binding() -> None:
    initial_lock = LiveLock.candidate_for_evidence_review(live_epoch=5)
    state_store = InMemoryAttestationStateStore()
    AttestationTracker(initial_lock, state_store).observe(_artifact_tuple())

    restarted_lock = LiveLock.candidate_for_evidence_review(live_epoch=5)
    restarted_tracker = AttestationTracker(restarted_lock, state_store)
    decision = restarted_tracker.observe(replace(_artifact_tuple(), build_hash=HASH_D))

    assert decision.changed is True
    assert decision.attestation.live_epoch == 6
    assert restarted_lock.state is LiveState.LOCKED


def test_recreated_tracker_rejects_live_epoch_rollback() -> None:
    state_store = InMemoryAttestationStateStore()
    AttestationTracker(
        LiveLock.locked(live_epoch=5),
        state_store,
    ).observe(_artifact_tuple())

    stale_tracker = AttestationTracker(LiveLock.locked(live_epoch=4), state_store)

    with pytest.raises(ValueError, match="stale_live_epoch_projection"):
        stale_tracker.observe(_artifact_tuple())


@pytest.mark.parametrize("field", ["build_hash", "risk_policy_hash", "hashed_subaccount"])
def test_attestation_tuple_rejects_non_canonical_hash_references(field: str) -> None:
    with pytest.raises(ValueError, match="canonical_sha256_reference_required"):
        replace(_artifact_tuple(), **{field: "sha256:not-a-canonical-digest"})
