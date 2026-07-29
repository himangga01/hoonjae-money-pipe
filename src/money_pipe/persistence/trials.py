"""SQL-backed immutable TrialRegistry snapshots with deterministic restart replay."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from money_pipe.domain.values import canonical_decimal_text, ensure_utc
from money_pipe.persistence.models import TrialRegistrySnapshotRow
from money_pipe.research.manifest import ManifestError
from money_pipe.research.trials import (
    TrialAttemptSnapshot,
    TrialDefinition,
    TrialEvent,
    TrialRegistry,
    TrialRegistrySnapshot,
    TrialStatus,
)


class TrialRegistryPersistenceError(RuntimeError):
    """A registry chain is absent, divergent, forged, or unavailable."""


class SqlAlchemyTrialRegistryStore:
    """Append immutable snapshots and replay the latest verified registry."""

    __slots__ = ("_clock", "_sessions")

    def __init__(
        self,
        sessions: Callable[[], Session],
        *,
        clock: Callable[[], datetime],
    ) -> None:
        if not callable(sessions) or not callable(clock):
            raise TypeError("trial_registry_store_dependencies_required")
        self._sessions = sessions
        self._clock = clock

    def append(self, registry: TrialRegistry) -> str:
        if not isinstance(registry, TrialRegistry):
            raise TrialRegistryPersistenceError("trial_registry_required")
        snapshot = registry.snapshot()
        canonical_json = _canonical_json(_snapshot_payload(snapshot))
        matrix_hash = _matrix_hash(registry)
        now = ensure_utc(self._clock())
        try:
            with self._sessions() as session, session.begin():
                identical = session.get(
                    TrialRegistrySnapshotRow,
                    snapshot.sequence_hash,
                )
                if identical is not None:
                    if (
                        identical.canonical_json != canonical_json
                        or identical.registry_key != registry.registry_key
                    ):
                        raise TrialRegistryPersistenceError(
                            "trial_registry_identity_conflict"
                        )
                    return snapshot.sequence_hash
                latest = session.scalar(
                    select(TrialRegistrySnapshotRow)
                    .where(
                        TrialRegistrySnapshotRow.registry_key
                        == registry.registry_key
                    )
                    .order_by(TrialRegistrySnapshotRow.event_count.desc())
                    .limit(1)
                    .with_for_update()
                )
                previous_hash: str | None = None
                if latest is not None:
                    previous = _snapshot_from_json(latest.canonical_json)
                    if (
                        len(previous.events) >= len(snapshot.events)
                        or previous.events
                        != snapshot.events[: len(previous.events)]
                    ):
                        raise TrialRegistryPersistenceError(
                            "trial_registry_history_conflict"
                        )
                    previous_hash = latest.sequence_hash
                session.add(
                    TrialRegistrySnapshotRow(
                        sequence_hash=snapshot.sequence_hash,
                        registry_key=registry.registry_key,
                        previous_sequence_hash=previous_hash,
                        event_count=len(snapshot.events),
                        canonical_json=canonical_json,
                        matrix_hash=matrix_hash,
                        created_at=now,
                        retained_until=_seven_year_retention(now),
                    )
                )
                session.flush()
                return snapshot.sequence_hash
        except TrialRegistryPersistenceError:
            raise
        except IntegrityError:
            raise TrialRegistryPersistenceError(
                "trial_registry_history_conflict"
            ) from None
        except SQLAlchemyError:
            raise TrialRegistryPersistenceError(
                "trial_registry_store_unavailable"
            ) from None

    def load_latest(self, registry_key: str) -> TrialRegistry:
        try:
            with self._sessions() as session:
                row = session.scalar(
                    select(TrialRegistrySnapshotRow)
                    .where(
                        TrialRegistrySnapshotRow.registry_key == registry_key
                    )
                    .order_by(TrialRegistrySnapshotRow.event_count.desc())
                    .limit(1)
                )
                if row is None:
                    raise TrialRegistryPersistenceError(
                        "trial_registry_not_found"
                    )
                snapshot = _snapshot_from_json(row.canonical_json)
                registry = TrialRegistry.restore(snapshot)
                if (
                    registry.registry_key != registry_key
                    or registry.sequence_hash != row.sequence_hash
                    or _matrix_hash(registry) != row.matrix_hash
                ):
                    raise TrialRegistryPersistenceError(
                        "trial_registry_snapshot_invalid"
                    )
                return registry
        except (ManifestError, TypeError, ValueError, KeyError, json.JSONDecodeError):
            raise TrialRegistryPersistenceError(
                "trial_registry_snapshot_invalid"
            ) from None
        except TrialRegistryPersistenceError:
            raise
        except SQLAlchemyError:
            raise TrialRegistryPersistenceError(
                "trial_registry_store_unavailable"
            ) from None


def _snapshot_payload(snapshot: TrialRegistrySnapshot) -> dict[str, object]:
    return {
        "attempts": [
            {
                "attempt_id": attempt.attempt_id,
                "daily_returns": (
                    None
                    if attempt.daily_returns is None
                    else [
                        [_time(date), canonical_decimal_text(value)]
                        for date, value in attempt.daily_returns
                    ]
                ),
                "result_viewed": attempt.result_viewed,
                "status": attempt.status.value,
                "trial_id": attempt.trial_id,
            }
            for attempt in snapshot.attempts
        ],
        "code_hash": snapshot.code_hash,
        "data_hash": snapshot.data_hash,
        "events": [event.payload() for event in snapshot.events],
        "expected_trials": [
            definition.payload() for definition in snapshot.expected_trials
        ],
        "family_id": snapshot.family_id,
        "registered_at": _time(snapshot.registered_at),
        "rejected_trials": list(snapshot.rejected_trials),
        "schema_version": "TRIAL_REGISTRY_SNAPSHOT_V1",
        "search_space": [
            [name, list(values)] for name, values in snapshot.search_space
        ],
        "selection_rule": snapshot.selection_rule,
        "sequence_hash": snapshot.sequence_hash,
    }


def _snapshot_from_json(value: str) -> TrialRegistrySnapshot:
    payload = json.loads(value)
    if payload.get("schema_version") != "TRIAL_REGISTRY_SNAPSHOT_V1":
        raise ValueError("trial_registry_snapshot_version_required")
    expected_trials = tuple(
        TrialDefinition(
            trial_id=item["trial_id"],
            parameters=tuple(
                (parameter[0], parameter[1])
                for parameter in item["parameters"]
            ),
        )
        for item in payload["expected_trials"]
    )
    events = tuple(
        TrialEvent(
            sequence=item["sequence"],
            occurred_at=_parse_time(item["occurred_at"]),
            status=TrialStatus(item["status"]),
            trial_id=item["trial_id"],
            attempt_id=item["attempt_id"],
            code_hash=item["code_hash"],
            data_hash=item["data_hash"],
            result_viewed=item["result_viewed"],
            return_vector_hash=item["return_vector_hash"],
            reason=item["reason"],
        )
        for item in payload["events"]
    )
    attempts = tuple(
        TrialAttemptSnapshot(
            trial_id=item["trial_id"],
            attempt_id=item["attempt_id"],
            status=TrialStatus(item["status"]),
            result_viewed=item["result_viewed"],
            daily_returns=(
                None
                if item["daily_returns"] is None
                else tuple(
                    (_parse_time(entry[0]), Decimal(entry[1]))
                    for entry in item["daily_returns"]
                )
            ),
        )
        for item in payload["attempts"]
    )
    return TrialRegistrySnapshot(
        family_id=payload["family_id"],
        search_space=tuple(
            (item[0], tuple(item[1])) for item in payload["search_space"]
        ),
        selection_rule=payload["selection_rule"],
        expected_trials=expected_trials,
        code_hash=payload["code_hash"],
        data_hash=payload["data_hash"],
        registered_at=_parse_time(payload["registered_at"]),
        events=events,
        attempts=attempts,
        rejected_trials=tuple(payload["rejected_trials"]),
        sequence_hash=payload["sequence_hash"],
    )


def _matrix_hash(registry: TrialRegistry) -> str | None:
    try:
        return registry.build_return_matrix().matrix_hash
    except ManifestError:
        return None


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _time(value: datetime) -> str:
    return ensure_utc(value).isoformat().replace("+00:00", "Z")


def _parse_time(value: str) -> datetime:
    return ensure_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def _seven_year_retention(value: datetime) -> datetime:
    try:
        return value.replace(year=value.year + 7)
    except ValueError:
        return value.replace(year=value.year + 7, day=28)
