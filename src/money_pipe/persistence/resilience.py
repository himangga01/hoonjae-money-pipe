"""Fail-closed database, replica, storage, and restore safety boundaries."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from threading import RLock
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc
from money_pipe.persistence.models import ExecutionControlRow, ExecutionIncidentRow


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


class AuditGapLatchStore(Protocol):
    """Durable latch port shared by recovery and execution-control adapters.

    A production adapter MUST persist the latch and atomically move every
    affected execution control to ``LATCHED_CRITICAL``.  The monitor refuses
    to create an implicit process-local latch because recreating that monitor
    must never clear an audit incident.
    """

    def is_latched(self) -> bool: ...

    def latch(self) -> None: ...


class InMemoryAuditGapLatchStore:
    """Explicit offline/test adapter whose state survives monitor recreation."""

    __slots__ = ("_latched", "_lock")

    def __init__(self) -> None:
        self._latched = False
        self._lock = RLock()

    def is_latched(self) -> bool:
        with self._lock:
            return self._latched

    def latch(self) -> None:
        with self._lock:
            self._latched = True


class SqlAlchemyAuditGapLatchStore:
    """Persist AUDIT_GAP and execution-control latch in one account UoW."""

    __slots__ = ("_clock", "_environment", "_hashed_account", "_sessions")

    def __init__(
        self,
        sessions: Callable[[], Session],
        *,
        environment: str,
        hashed_account: str,
        clock: Callable[[], datetime],
    ) -> None:
        if not callable(sessions) or not callable(clock):
            raise TypeError("audit_gap_store_dependencies_required")
        if environment not in {"TESTNET", "LIVE"}:
            raise DatabaseBoundaryError("execution_environment_required")
        if not is_canonical_sha256_reference(hashed_account):
            raise DatabaseBoundaryError("canonical_hashed_account_required")
        self._sessions = sessions
        self._environment = environment
        self._hashed_account = hashed_account
        self._clock = clock

    def is_latched(self) -> bool:
        try:
            with self._sessions() as session:
                control = session.scalar(
                    select(ExecutionControlRow).where(
                        ExecutionControlRow.environment == self._environment,
                        ExecutionControlRow.hashed_account == self._hashed_account,
                    )
                )
                if control is None:
                    return True
                if (
                    control.state == "LATCHED_CRITICAL"
                    and control.reason == "audit_gap"
                ):
                    return True
                incident = session.scalar(
                    select(ExecutionIncidentRow).where(
                        ExecutionIncidentRow.execution_control_id
                        == control.execution_control_id,
                        ExecutionIncidentRow.reason == "audit_gap",
                        ExecutionIncidentRow.state == "OPEN",
                    )
                )
                return incident is not None
        except SQLAlchemyError:
            return True

    def latch(self) -> None:
        now = ensure_utc(self._clock())
        correlation_ref = _audit_gap_correlation_ref(
            self._environment,
            self._hashed_account,
        )
        try:
            with self._sessions() as session, session.begin():
                _lock_audit_gap_account(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                control = session.scalar(
                    select(ExecutionControlRow)
                    .where(
                        ExecutionControlRow.environment == self._environment,
                        ExecutionControlRow.hashed_account == self._hashed_account,
                    )
                    .with_for_update()
                )
                if control is None:
                    raise DatabaseBoundaryError(
                        "execution_control_required_for_audit_gap"
                    )
                existing = session.scalar(
                    select(ExecutionIncidentRow)
                    .where(
                        ExecutionIncidentRow.execution_control_id
                        == control.execution_control_id,
                        ExecutionIncidentRow.reason == "audit_gap",
                        ExecutionIncidentRow.state == "OPEN",
                    )
                    .with_for_update()
                )
                if existing is not None:
                    if control.state != "LATCHED_CRITICAL":
                        raise DatabaseBoundaryError(
                            "audit_gap_execution_control_conflict"
                        )
                    return
                control.state = "LATCHED_CRITICAL"
                control.live_state = "LOCKED"
                control.live_epoch += 1
                control.incident_epoch += 1
                control.reason = "audit_gap"
                control.version += 1
                control.updated_at = now
                session.add(
                    ExecutionIncidentRow(
                        incident_id=str(
                            uuid5(
                                NAMESPACE_URL,
                                "money-pipe:audit-gap:" + correlation_ref,
                            )
                        ),
                        execution_control_id=control.execution_control_id,
                        correlation_ref=correlation_ref,
                        reason="audit_gap",
                        state="OPEN",
                        opened_at=now,
                        resolved_at=None,
                    )
                )
        except DatabaseBoundaryError:
            raise
        except SQLAlchemyError:
            raise DatabaseBoundaryError(
                "audit_gap_latch_repository_unavailable"
            ) from None


class DatabaseBoundaryMonitor:
    """Evaluate observations against an injected permanent audit-gap latch."""

    __slots__ = ("_latch_store",)

    def __init__(self, *, latch_store: AuditGapLatchStore) -> None:
        if latch_store is None or not callable(getattr(latch_store, "is_latched", None)):
            raise TypeError("audit_gap_latch_store_required")
        if not callable(getattr(latch_store, "latch", None)):
            raise TypeError("audit_gap_latch_store_required")
        self._latch_store = latch_store

    def observe(
        self,
        observation: DatabaseBoundaryObservation,
    ) -> DatabaseSafetyDecision:
        _require_observation(observation)
        if (
            not observation.worm_anchor_matches
            or not observation.tombstone_catalog_matches
        ):
            self._latch_store.latch()
        if self._latch_store.is_latched():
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


def _audit_gap_correlation_ref(environment: str, hashed_account: str) -> str:
    material = f"AUDIT_GAP_V1|{environment}|{hashed_account}".encode("ascii")
    return "sha256:" + hashlib.sha256(material).hexdigest()


def _lock_audit_gap_account(
    session: Session,
    environment: str,
    hashed_account: str,
) -> None:
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        return
    material = f"{environment}\0{hashed_account}".encode()
    lock_key = int.from_bytes(
        hashlib.sha256(material).digest()[:8],
        "big",
        signed=True,
    )
    session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_key)"),
        {"lock_key": lock_key},
    )
