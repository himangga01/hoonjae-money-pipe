"""Fail-closed database, replica, storage, and restore safety boundaries."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from money_pipe.domain.errors import SafeDomainError


class DatabaseBoundaryError(SafeDomainError):
    """A database boundary observation or transaction is invalid."""


class StorageFullError(OSError):
    """Typed storage exhaustion raised by persistence adapters."""


class DatabaseBoundaryState(StrEnum):
    """Closed operational states with deterministic safety consequences."""

    HEALTHY = "HEALTHY"
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    STORAGE_EXHAUSTED = "STORAGE_EXHAUSTED"
    STALE_REPLICA = "STALE_REPLICA"
    RESTORE_LIVE_LOCKED = "RESTORE_LIVE_LOCKED"
    AUDIT_GAP = "AUDIT_GAP"


@dataclass(frozen=True, slots=True)
class DatabaseBoundaryObservation:
    """Secret-free local health observations from one sampling instant."""

    primary_available: bool
    write_probe_succeeded: bool
    storage_free_bytes: int
    minimum_storage_free_bytes: int
    replica_lag_seconds: int
    maximum_replica_lag_seconds: int
    restore_in_progress: bool
    worm_anchor_matches: bool
    tombstone_catalog_matches: bool


@dataclass(frozen=True, slots=True)
class DatabaseSafetyDecision:
    """Fail-closed decision; it can permit testnet risk but never live authority."""

    state: DatabaseBoundaryState
    allow_new_risk: bool
    live_state: str = "LOCKED"
    live_authority_granted: bool = False
    incident_user_closure_required: bool = False


class CommitTransaction(Protocol):
    """Minimal transaction boundary used by the disk-full guard."""

    def commit(self) -> None: ...

    def rollback(self) -> None: ...


class DatabaseBoundaryMonitor:
    """Evaluate observations and permanently retain any audit-gap latch."""

    __slots__ = ("_audit_gap_latched",)

    def __init__(self) -> None:
        self._audit_gap_latched = False

    def observe(
        self,
        observation: DatabaseBoundaryObservation,
    ) -> DatabaseSafetyDecision:
        _require_observation(observation)
        if (
            not observation.worm_anchor_matches
            or not observation.tombstone_catalog_matches
        ):
            self._audit_gap_latched = True
        if self._audit_gap_latched:
            return _blocked(
                DatabaseBoundaryState.AUDIT_GAP,
                user_closure_required=True,
            )
        if observation.restore_in_progress:
            return _blocked(DatabaseBoundaryState.RESTORE_LIVE_LOCKED)
        if not observation.primary_available or not observation.write_probe_succeeded:
            return _blocked(DatabaseBoundaryState.DATABASE_UNAVAILABLE)
        if observation.storage_free_bytes < observation.minimum_storage_free_bytes:
            return _blocked(DatabaseBoundaryState.STORAGE_EXHAUSTED)
        if observation.replica_lag_seconds > observation.maximum_replica_lag_seconds:
            return _blocked(DatabaseBoundaryState.STALE_REPLICA)
        return DatabaseSafetyDecision(
            state=DatabaseBoundaryState.HEALTHY,
            allow_new_risk=True,
        )


def guarded_commit(transaction: CommitTransaction) -> DatabaseSafetyDecision:
    """Convert typed disk exhaustion into rollback and a stable safety decision."""
    if transaction is None or not callable(getattr(transaction, "commit", None)):
        raise DatabaseBoundaryError("commit_transaction_required")
    if not callable(getattr(transaction, "rollback", None)):
        raise DatabaseBoundaryError("rollback_transaction_required")
    try:
        transaction.commit()
    except StorageFullError:
        transaction.rollback()
        return _blocked(DatabaseBoundaryState.STORAGE_EXHAUSTED)
    return DatabaseSafetyDecision(
        state=DatabaseBoundaryState.HEALTHY,
        allow_new_risk=True,
    )


def _blocked(
    state: DatabaseBoundaryState,
    *,
    user_closure_required: bool = False,
) -> DatabaseSafetyDecision:
    return DatabaseSafetyDecision(
        state=state,
        allow_new_risk=False,
        incident_user_closure_required=user_closure_required,
    )


def _require_observation(observation: DatabaseBoundaryObservation) -> None:
    if not isinstance(observation, DatabaseBoundaryObservation):
        raise DatabaseBoundaryError("database_boundary_observation_required")
    booleans = (
        observation.primary_available,
        observation.write_probe_succeeded,
        observation.restore_in_progress,
        observation.worm_anchor_matches,
        observation.tombstone_catalog_matches,
    )
    if any(not isinstance(value, bool) for value in booleans):
        raise DatabaseBoundaryError("boolean_database_observation_required")
    integers = (
        observation.storage_free_bytes,
        observation.minimum_storage_free_bytes,
        observation.replica_lag_seconds,
        observation.maximum_replica_lag_seconds,
    )
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in integers
    ):
        raise DatabaseBoundaryError("nonnegative_database_metric_required")
    if observation.minimum_storage_free_bytes == 0:
        raise DatabaseBoundaryError("positive_storage_threshold_required")
