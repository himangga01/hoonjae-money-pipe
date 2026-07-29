"""Append-only preregistered trial attempts and aligned return matrices."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import canonical_decimal_text, ensure_utc
from money_pipe.research.manifest import ManifestError, canonical_hash

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


class TrialStatus(StrEnum):
    """Append-only registry event state."""

    REGISTERED = "REGISTERED"
    STARTED = "STARTED"
    RESULT_VIEWED = "RESULT_VIEWED"
    FAILED = "FAILED"
    ABANDONED = "ABANDONED"
    COMPLETED = "COMPLETED"
    REJECTED_CONSTRAINT = "REJECTED_CONSTRAINT"


@dataclass(frozen=True, slots=True)
class TrialDefinition:
    """One immutable preregistered strategy/policy parameter assignment."""

    trial_id: str
    parameters: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        _identifier(self.trial_id, "canonical_trial_id_required")
        if (
            not isinstance(self.parameters, tuple)
            or not all(
                isinstance(item, tuple)
                and len(item) == 2
                and all(isinstance(value, str) and value for value in item)
                for item in self.parameters
            )
        ):
            raise ManifestError("canonical_trial_parameters_required")
        names = tuple(name for name, _ in self.parameters)
        if names != tuple(sorted(names)) or len(set(names)) != len(names):
            raise ManifestError("ordered_unique_trial_parameters_required")

    def payload(self) -> dict[str, object]:
        return {
            "parameters": [[name, value] for name, value in self.parameters],
            "trial_id": self.trial_id,
        }


@dataclass(frozen=True, slots=True)
class TrialEvent:
    """Immutable append-only event; prior entries are never rewritten."""

    sequence: int
    occurred_at: datetime
    status: TrialStatus
    trial_id: str | None
    attempt_id: str | None
    code_hash: str
    data_hash: str
    result_viewed: bool
    return_vector_hash: str | None
    reason: str | None

    def payload(self) -> dict[str, object]:
        return {
            "attempt_id": self.attempt_id,
            "code_hash": self.code_hash,
            "data_hash": self.data_hash,
            "occurred_at": self.occurred_at.isoformat().replace("+00:00", "Z"),
            "reason": self.reason,
            "result_viewed": self.result_viewed,
            "return_vector_hash": self.return_vector_hash,
            "sequence": self.sequence,
            "status": self.status.value,
            "trial_id": self.trial_id,
        }


@dataclass(frozen=True, slots=True)
class TrialReturnMatrix:
    """Chronologically aligned cost-complete OOS returns."""

    dates: tuple[datetime, ...]
    trial_ids: tuple[str, ...]
    rows: tuple[tuple[Decimal, ...], ...]
    matrix_hash: str


@dataclass(frozen=True, slots=True)
class TrialAttemptSnapshot:
    """Replayable state for one attempt, including its canonical return vector."""

    trial_id: str
    attempt_id: str
    status: TrialStatus
    result_viewed: bool
    daily_returns: tuple[tuple[datetime, Decimal], ...] | None


@dataclass(frozen=True, slots=True)
class TrialRegistrySnapshot:
    """Immutable durable snapshot used to reconstruct an append-only registry."""

    family_id: str
    search_space: tuple[tuple[str, tuple[str, ...]], ...]
    selection_rule: str
    expected_trials: tuple[TrialDefinition, ...]
    code_hash: str
    data_hash: str
    registered_at: datetime
    events: tuple[TrialEvent, ...]
    attempts: tuple[TrialAttemptSnapshot, ...]
    rejected_trials: tuple[str, ...]
    sequence_hash: str


@dataclass(slots=True)
class _AttemptState:
    trial_id: str
    attempt_id: str
    status: TrialStatus
    result_viewed: bool
    daily_returns: tuple[tuple[datetime, Decimal], ...] | None


class TrialRegistry:
    """In-memory append-only domain model suitable for a durable repository adapter."""

    __slots__ = (
        "_attempts",
        "_code_hash",
        "_data_hash",
        "_definitions",
        "_events",
        "_family_id",
        "_registered_at",
        "_rejected_trials",
        "_search_space",
        "_selection_rule",
    )

    def __init__(
        self,
        *,
        family_id: str,
        search_space: tuple[tuple[str, tuple[str, ...]], ...],
        selection_rule: str,
        expected_trials: tuple[TrialDefinition, ...],
        code_hash: str,
        data_hash: str,
        registered_at: datetime,
    ) -> None:
        _identifier(family_id, "canonical_trial_family_required")
        if not isinstance(selection_rule, str) or not selection_rule:
            raise ManifestError("selection_rule_required")
        _hash(code_hash)
        _hash(data_hash)
        _utc(registered_at)
        if (
            not isinstance(expected_trials, tuple)
            or not expected_trials
            or not all(isinstance(trial, TrialDefinition) for trial in expected_trials)
        ):
            raise ManifestError("expected_trials_required")
        trial_ids = tuple(trial.trial_id for trial in expected_trials)
        if trial_ids != tuple(sorted(trial_ids)) or len(set(trial_ids)) != len(trial_ids):
            raise ManifestError("ordered_unique_expected_trials_required")
        if (
            not isinstance(search_space, tuple)
            or not all(
                isinstance(item, tuple)
                and len(item) == 2
                and isinstance(item[0], str)
                and item[0]
                and isinstance(item[1], tuple)
                and item[1]
                and all(isinstance(value, str) and value for value in item[1])
                for item in search_space
            )
        ):
            raise ManifestError("canonical_search_space_required")
        dimensions = tuple(name for name, _ in search_space)
        if dimensions != tuple(sorted(dimensions)) or len(set(dimensions)) != len(dimensions):
            raise ManifestError("ordered_unique_search_space_required")
        self._family_id = family_id
        self._search_space = search_space
        self._selection_rule = selection_rule
        self._definitions = {trial.trial_id: trial for trial in expected_trials}
        self._code_hash = code_hash
        self._data_hash = data_hash
        self._registered_at = registered_at
        self._events: list[TrialEvent] = []
        self._attempts: dict[str, _AttemptState] = {}
        self._rejected_trials: set[str] = set()
        self._append(
            status=TrialStatus.REGISTERED,
            trial_id=None,
            attempt_id=None,
            result_viewed=False,
            return_vector_hash=None,
            reason=None,
        )

    @classmethod
    def preregister(
        cls,
        *,
        family_id: str,
        search_space: tuple[tuple[str, tuple[str, ...]], ...],
        selection_rule: str,
        expected_trials: tuple[TrialDefinition, ...],
        code_hash: str,
        data_hash: str,
        registered_at: datetime,
    ) -> "TrialRegistry":
        return cls(
            family_id=family_id,
            search_space=search_space,
            selection_rule=selection_rule,
            expected_trials=expected_trials,
            code_hash=code_hash,
            data_hash=data_hash,
            registered_at=registered_at,
        )

    @property
    def family_id(self) -> str:
        return self._family_id

    @property
    def code_hash(self) -> str:
        return self._code_hash

    @property
    def data_hash(self) -> str:
        return self._data_hash

    @property
    def expected_trials(self) -> tuple[TrialDefinition, ...]:
        return tuple(self._definitions.values())

    @property
    def events(self) -> tuple[TrialEvent, ...]:
        return tuple(self._events)

    @property
    def sequence_hash(self) -> str:
        return canonical_hash(
            {
                "events": [event.payload() for event in self._events],
                "family_id": self._family_id,
                "schema_version": "TRIAL_REGISTRY_V1",
                "search_space": [
                    [name, list(values)] for name, values in self._search_space
                ],
                "selection_rule": self._selection_rule,
                "trials": [
                    definition.payload() for definition in self._definitions.values()
                ],
            }
        )

    @property
    def registry_key(self) -> str:
        """Stable identity shared by every append-only state of this registry."""
        return canonical_hash(
            {
                "code_hash": self._code_hash,
                "data_hash": self._data_hash,
                "family_id": self._family_id,
                "schema_version": "TRIAL_REGISTRY_ID_V1",
            }
        )

    def snapshot(self) -> TrialRegistrySnapshot:
        """Return all state required for exact restart replay."""
        return TrialRegistrySnapshot(
            family_id=self._family_id,
            search_space=self._search_space,
            selection_rule=self._selection_rule,
            expected_trials=tuple(self._definitions.values()),
            code_hash=self._code_hash,
            data_hash=self._data_hash,
            registered_at=self._registered_at,
            events=tuple(self._events),
            attempts=tuple(
                TrialAttemptSnapshot(
                    trial_id=state.trial_id,
                    attempt_id=state.attempt_id,
                    status=state.status,
                    result_viewed=state.result_viewed,
                    daily_returns=state.daily_returns,
                )
                for _, state in sorted(self._attempts.items())
            ),
            rejected_trials=tuple(sorted(self._rejected_trials)),
            sequence_hash=self.sequence_hash,
        )

    @classmethod
    def restore(cls, snapshot: TrialRegistrySnapshot) -> "TrialRegistry":
        """Replay a durable snapshot and reject any forged or divergent event."""
        if not isinstance(snapshot, TrialRegistrySnapshot):
            raise ManifestError("trial_registry_snapshot_required")
        registry = cls.preregister(
            family_id=snapshot.family_id,
            search_space=snapshot.search_space,
            selection_rule=snapshot.selection_rule,
            expected_trials=snapshot.expected_trials,
            code_hash=snapshot.code_hash,
            data_hash=snapshot.data_hash,
            registered_at=snapshot.registered_at,
        )
        if not snapshot.events or registry.events[0] != snapshot.events[0]:
            raise ManifestError("trial_registry_snapshot_invalid")
        attempts = {attempt.attempt_id: attempt for attempt in snapshot.attempts}
        if len(attempts) != len(snapshot.attempts):
            raise ManifestError("trial_registry_snapshot_invalid")
        for expected in snapshot.events[1:]:
            trial_id = expected.trial_id
            attempt_id = expected.attempt_id
            if expected.status is TrialStatus.STARTED:
                if trial_id is None or attempt_id is None:
                    raise ManifestError("trial_registry_snapshot_invalid")
                registry.start_attempt(
                    trial_id=trial_id,
                    attempt_id=attempt_id,
                    code_hash=expected.code_hash,
                    data_hash=expected.data_hash,
                )
            elif expected.status is TrialStatus.RESULT_VIEWED:
                if attempt_id is None:
                    raise ManifestError("trial_registry_snapshot_invalid")
                registry.mark_result_viewed(attempt_id)
            elif expected.status is TrialStatus.FAILED:
                if attempt_id is None or expected.reason is None:
                    raise ManifestError("trial_registry_snapshot_invalid")
                registry.fail_attempt(attempt_id, reason=expected.reason)
            elif expected.status is TrialStatus.ABANDONED:
                if attempt_id is None or expected.reason is None:
                    raise ManifestError("trial_registry_snapshot_invalid")
                registry.abandon_attempt(attempt_id, reason=expected.reason)
            elif expected.status is TrialStatus.COMPLETED:
                attempt = attempts.get(attempt_id or "")
                if attempt is None or attempt.daily_returns is None:
                    raise ManifestError("trial_registry_snapshot_invalid")
                if expected.reason == "no_trade":
                    registry.complete_attempt(
                        attempt.attempt_id,
                        daily_returns=(),
                        no_trade=True,
                        no_trade_dates=tuple(
                            date for date, _ in attempt.daily_returns
                        ),
                    )
                else:
                    registry.complete_attempt(
                        attempt.attempt_id,
                        daily_returns=attempt.daily_returns,
                    )
            elif expected.status is TrialStatus.REJECTED_CONSTRAINT:
                if trial_id is None or expected.reason is None:
                    raise ManifestError("trial_registry_snapshot_invalid")
                registry.reject_before_execution(trial_id, reason=expected.reason)
            else:
                raise ManifestError("trial_registry_snapshot_invalid")
            if registry.events[-1] != expected:
                raise ManifestError("trial_registry_snapshot_invalid")
        replayed = registry.snapshot()
        if (
            replayed.attempts != snapshot.attempts
            or replayed.rejected_trials != snapshot.rejected_trials
            or replayed.sequence_hash != snapshot.sequence_hash
        ):
            raise ManifestError("trial_registry_snapshot_invalid")
        return registry

    def start_attempt(
        self,
        *,
        trial_id: str,
        attempt_id: str,
        code_hash: str,
        data_hash: str,
    ) -> None:
        if trial_id not in self._definitions:
            raise ManifestError("trial_not_preregistered")
        _identifier(attempt_id, "canonical_attempt_id_required")
        if attempt_id in self._attempts:
            raise ManifestError("duplicate_trial_attempt")
        if code_hash != self._code_hash or data_hash != self._data_hash:
            raise ManifestError("trial_artifact_hash_mismatch")
        state = _AttemptState(
            trial_id=trial_id,
            attempt_id=attempt_id,
            status=TrialStatus.STARTED,
            result_viewed=False,
            daily_returns=None,
        )
        self._attempts[attempt_id] = state
        self._append(
            status=TrialStatus.STARTED,
            trial_id=trial_id,
            attempt_id=attempt_id,
            result_viewed=False,
            return_vector_hash=None,
            reason=None,
        )

    def mark_result_viewed(self, attempt_id: str) -> None:
        state = self._active_attempt(attempt_id)
        if state.status not in {TrialStatus.STARTED, TrialStatus.RESULT_VIEWED}:
            raise ManifestError("trial_attempt_not_viewable")
        state.status = TrialStatus.RESULT_VIEWED
        state.result_viewed = True
        self._append(
            status=TrialStatus.RESULT_VIEWED,
            trial_id=state.trial_id,
            attempt_id=attempt_id,
            result_viewed=True,
            return_vector_hash=None,
            reason=None,
        )

    def fail_attempt(self, attempt_id: str, *, reason: str) -> None:
        self._close_without_result(attempt_id, TrialStatus.FAILED, reason)

    def abandon_attempt(self, attempt_id: str, *, reason: str) -> None:
        self._close_without_result(attempt_id, TrialStatus.ABANDONED, reason)

    def complete_attempt(
        self,
        attempt_id: str,
        *,
        daily_returns: tuple[tuple[datetime, Decimal], ...],
        no_trade: bool = False,
        no_trade_dates: tuple[datetime, ...] = (),
    ) -> None:
        state = self._active_attempt(attempt_id)
        if state.status is TrialStatus.COMPLETED:
            raise ManifestError("trial_attempt_already_completed")
        vector = _canonical_return_vector(
            daily_returns,
            no_trade=no_trade,
            no_trade_dates=no_trade_dates,
        )
        state.status = TrialStatus.COMPLETED
        state.daily_returns = vector
        result_hash = canonical_hash(
            [
                {
                    "date": date.isoformat().replace("+00:00", "Z"),
                    "return": canonical_decimal_text(value),
                }
                for date, value in vector
            ]
        )
        self._append(
            status=TrialStatus.COMPLETED,
            trial_id=state.trial_id,
            attempt_id=attempt_id,
            result_viewed=state.result_viewed,
            return_vector_hash=result_hash,
            reason="no_trade" if no_trade else None,
        )

    def reject_before_execution(self, trial_id: str, *, reason: str) -> None:
        if trial_id not in self._definitions:
            raise ManifestError("trial_not_preregistered")
        if not isinstance(reason, str) or not reason:
            raise ManifestError("trial_rejection_reason_required")
        if any(state.trial_id == trial_id for state in self._attempts.values()):
            raise ManifestError("preexecution_rejection_too_late")
        self._rejected_trials.add(trial_id)
        self._append(
            status=TrialStatus.REJECTED_CONSTRAINT,
            trial_id=trial_id,
            attempt_id=None,
            result_viewed=False,
            return_vector_hash=None,
            reason=reason,
        )

    def promotion_blockers(self) -> tuple[str, ...]:
        blockers: list[str] = []
        for attempt_id in sorted(self._attempts):
            state = self._attempts[attempt_id]
            if state.status is TrialStatus.COMPLETED:
                continue
            prefix = (
                "viewed_attempt_incomplete"
                if state.result_viewed
                else "incomplete_attempt"
            )
            blockers.append(f"{prefix}:{attempt_id}")
        return tuple(blockers)

    def assert_complete(self) -> None:
        if self.promotion_blockers():
            raise ManifestError("incomplete_trial_registry")
        for trial_id in self._definitions:
            if trial_id in self._rejected_trials:
                continue
            if not any(
                state.trial_id == trial_id and state.status is TrialStatus.COMPLETED
                for state in self._attempts.values()
            ):
                raise ManifestError("incomplete_trial_registry")

    def build_return_matrix(self) -> TrialReturnMatrix:
        """Build ordered columns; completed no-trade trials remain all-zero."""
        self.assert_complete()
        trial_ids: list[str] = []
        columns: list[tuple[tuple[datetime, Decimal], ...]] = []
        for trial_id in self._definitions:
            if trial_id in self._rejected_trials:
                continue
            completed = [
                state
                for state in self._attempts.values()
                if state.trial_id == trial_id and state.status is TrialStatus.COMPLETED
            ]
            state = completed[-1]
            if state.daily_returns is None:
                raise ManifestError("incomplete_trial_registry")
            trial_ids.append(trial_id)
            columns.append(state.daily_returns)
        if not columns:
            raise ManifestError("empty_trial_return_matrix")
        dates = tuple(date for date, _ in columns[0])
        if any(tuple(date for date, _ in column) != dates for column in columns):
            raise ManifestError("aligned_trial_dates_required")
        rows = tuple(
            tuple(column[row][1] for column in columns)
            for row in range(len(dates))
        )
        payload = {
            "code_hash": self._code_hash,
            "data_hash": self._data_hash,
            "dates": [date.isoformat().replace("+00:00", "Z") for date in dates],
            "registry_sequence_hash": self.sequence_hash,
            "rows": [
                [canonical_decimal_text(value) for value in row]
                for row in rows
            ],
            "schema_version": "TRIAL_RETURN_MATRIX_V1",
            "trial_ids": trial_ids,
        }
        return TrialReturnMatrix(
            dates=dates,
            trial_ids=tuple(trial_ids),
            rows=rows,
            matrix_hash=canonical_hash(payload),
        )

    def _active_attempt(self, attempt_id: str) -> _AttemptState:
        state = self._attempts.get(attempt_id)
        if state is None:
            raise ManifestError("trial_attempt_not_found")
        return state

    def _close_without_result(
        self,
        attempt_id: str,
        status: TrialStatus,
        reason: str,
    ) -> None:
        state = self._active_attempt(attempt_id)
        if state.status not in {TrialStatus.STARTED, TrialStatus.RESULT_VIEWED}:
            raise ManifestError("trial_attempt_not_active")
        if not isinstance(reason, str) or not reason:
            raise ManifestError("trial_failure_reason_required")
        state.status = status
        self._append(
            status=status,
            trial_id=state.trial_id,
            attempt_id=attempt_id,
            result_viewed=state.result_viewed,
            return_vector_hash=None,
            reason=reason,
        )

    def _append(
        self,
        *,
        status: TrialStatus,
        trial_id: str | None,
        attempt_id: str | None,
        result_viewed: bool,
        return_vector_hash: str | None,
        reason: str | None,
    ) -> None:
        sequence = len(self._events)
        self._events.append(
            TrialEvent(
                sequence=sequence,
                occurred_at=self._registered_at + timedelta(microseconds=sequence),
                status=status,
                trial_id=trial_id,
                attempt_id=attempt_id,
                code_hash=self._code_hash,
                data_hash=self._data_hash,
                result_viewed=result_viewed,
                return_vector_hash=return_vector_hash,
                reason=reason,
            )
        )


def _canonical_return_vector(
    values: tuple[tuple[datetime, Decimal], ...],
    *,
    no_trade: bool,
    no_trade_dates: tuple[datetime, ...],
) -> tuple[tuple[datetime, Decimal], ...]:
    if not isinstance(no_trade, bool):
        raise ManifestError("no_trade_flag_required")
    if no_trade:
        if values or not isinstance(no_trade_dates, tuple) or not no_trade_dates:
            raise ManifestError("no_trade_dates_required")
        for date in no_trade_dates:
            _utc(date)
        if no_trade_dates != tuple(sorted(no_trade_dates)) or len(set(no_trade_dates)) != len(
            no_trade_dates
        ):
            raise ManifestError("ordered_unique_return_dates_required")
        return tuple((date, Decimal(0)) for date in no_trade_dates)
    if not isinstance(values, tuple) or not values:
        raise ManifestError("trial_daily_returns_required")
    dates: list[datetime] = []
    for item in values:
        if not isinstance(item, tuple) or len(item) != 2:
            raise ManifestError("canonical_daily_return_required")
        date, value = item
        _utc(date)
        if not isinstance(value, Decimal) or not value.is_finite() or value <= -1:
            raise ManifestError("finite_daily_return_required")
        dates.append(date)
    if tuple(dates) != tuple(sorted(dates)) or len(set(dates)) != len(dates):
        raise ManifestError("ordered_unique_return_dates_required")
    return values


def _identifier(value: str, code: str) -> None:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ManifestError(code)


def _hash(value: str) -> None:
    if not is_canonical_sha256_reference(value):
        raise ManifestError("canonical_sha256_reference_required")


def _utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except (TypeError, ValueError) as exc:
        raise ManifestError("utc_datetime_required") from exc
