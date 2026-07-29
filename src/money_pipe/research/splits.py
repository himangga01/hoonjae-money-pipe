"""RESEARCH_PROTOCOL_V1 expanding walk-forward and one-time holdout state."""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Protocol

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.research.manifest import ManifestError, TimeRange


@dataclass(frozen=True, slots=True)
class ResearchProtocol:
    """Normative walk-forward and final-holdout durations."""

    version: str = "RESEARCH_PROTOCOL_V1"
    minimum_train_days: int = 730
    oos_days: int = 90
    step_days: int = 90
    minimum_folds: int = 8
    holdout_days: int = 365
    holdout_minimum_trades: int = 30

    def __post_init__(self) -> None:
        if self.version != "RESEARCH_PROTOCOL_V1":
            raise ManifestError("research_protocol_version_required")
        for value in (
            self.minimum_train_days,
            self.oos_days,
            self.step_days,
            self.minimum_folds,
            self.holdout_days,
            self.holdout_minimum_trades,
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ManifestError("positive_research_protocol_value_required")


@dataclass(frozen=True, slots=True)
class WalkForwardFold:
    """One selection-frozen expanding train and OOS segment."""

    index: int
    train: TimeRange
    oos: TimeRange
    selection_frozen_at: object
    purge_days: int
    embargo_days: int
    embargo_until: object


@dataclass(frozen=True, slots=True)
class ResearchPlan:
    """All pre-holdout folds and the final untouched interval."""

    protocol: ResearchProtocol
    folds: tuple[WalkForwardFold, ...]
    holdout: TimeRange


class HoldoutState(StrEnum):
    """Closed one-time reveal lifecycle."""

    FROZEN = "FROZEN"
    REVEALED = "REVEALED"
    CONSUMED = "CONSUMED"


@dataclass(frozen=True, slots=True)
class HoldoutReceipt:
    """Evidence returned by the sole valid holdout reveal."""

    state: HoldoutState
    holdout: TimeRange
    candidate_hash: str
    completed_trades: int


class HoldoutGuard:
    """Process-local primitive binding one holdout to one frozen candidate."""

    __slots__ = ("_candidate_hash", "_holdout", "_minimum_trades", "_state")

    def __init__(
        self,
        holdout: TimeRange,
        frozen_candidate_hash: str,
        minimum_trades: int = 30,
    ) -> None:
        if not isinstance(holdout, TimeRange):
            raise ManifestError("holdout_range_required")
        if not is_canonical_sha256_reference(frozen_candidate_hash):
            raise ManifestError("canonical_sha256_reference_required")
        if (
            isinstance(minimum_trades, bool)
            or not isinstance(minimum_trades, int)
            or minimum_trades <= 0
        ):
            raise ManifestError("positive_holdout_trade_minimum_required")
        self._holdout = holdout
        self._candidate_hash = frozen_candidate_hash
        self._minimum_trades = minimum_trades
        self._state = HoldoutState.FROZEN

    @property
    def holdout(self) -> TimeRange:
        return self._holdout

    @property
    def frozen_candidate_hash(self) -> str:
        return self._candidate_hash

    @property
    def state(self) -> HoldoutState:
        return self._state

    def reveal(self, *, candidate_hash: str, completed_trades: int) -> HoldoutReceipt:
        """Reveal exactly once, only for the pre-bound candidate and >=30 trades."""
        if self._state is not HoldoutState.FROZEN:
            raise ManifestError("holdout_already_revealed")
        if candidate_hash != self._candidate_hash:
            self._state = HoldoutState.CONSUMED
            raise ManifestError("holdout_consumed_by_candidate_change")
        if (
            isinstance(completed_trades, bool)
            or not isinstance(completed_trades, int)
            or completed_trades < self._minimum_trades
        ):
            raise ManifestError("holdout_trade_minimum_not_met")
        self._state = HoldoutState.REVEALED
        return HoldoutReceipt(
            state=self._state,
            holdout=self._holdout,
            candidate_hash=candidate_hash,
            completed_trades=completed_trades,
        )

    def assert_candidate_unchanged(self, candidate_hash: str) -> None:
        """Consume revealed evidence if any strategy/policy binding changes."""
        if candidate_hash != self._candidate_hash:
            self._state = HoldoutState.CONSUMED
            raise ManifestError("holdout_consumed_by_candidate_change")
        if self._state is HoldoutState.CONSUMED:
            raise ManifestError("holdout_consumed_by_candidate_change")


class HoldoutConsumptionStore(Protocol):
    """Atomic durable boundary for one-time holdout consumption."""

    durable: bool

    def consume_once(
        self,
        *,
        evaluation_id: str,
        holdout: TimeRange,
        candidate_hash: str,
        risk_policy_hash: str,
        completed_trades: int,
        minimum_trades: int,
    ) -> HoldoutReceipt:
        """Atomically persist and return the sole valid reveal receipt."""


class OfflineInMemoryHoldoutConsumptionStore:
    """Explicit offline/test-only store; state is not durable across restarts."""

    durable = False

    def __init__(self) -> None:
        self._entries: dict[str, tuple[str, str, HoldoutGuard]] = {}

    def consume_once(
        self,
        *,
        evaluation_id: str,
        holdout: TimeRange,
        candidate_hash: str,
        risk_policy_hash: str,
        completed_trades: int,
        minimum_trades: int,
    ) -> HoldoutReceipt:
        if not isinstance(evaluation_id, str) or not evaluation_id:
            raise ManifestError("evaluation_id_required")
        if not is_canonical_sha256_reference(risk_policy_hash):
            raise ManifestError("canonical_sha256_reference_required")
        entry = self._entries.get(evaluation_id)
        if entry is None:
            guard = HoldoutGuard(
                holdout=holdout,
                frozen_candidate_hash=candidate_hash,
                minimum_trades=minimum_trades,
            )
            self._entries[evaluation_id] = (candidate_hash, risk_policy_hash, guard)
        else:
            stored_candidate_hash, stored_risk_policy_hash, guard = entry
            if (
                candidate_hash != stored_candidate_hash
                or risk_policy_hash != stored_risk_policy_hash
                or holdout != guard.holdout
            ):
                guard.assert_candidate_unchanged("")
        return guard.reveal(
            candidate_hash=candidate_hash,
            completed_trades=completed_trades,
        )


def build_research_plan(
    *,
    dataset_range: TimeRange,
    lookback_days: int,
    max_holding_days: int,
    protocol: ResearchProtocol | None = None,
) -> ResearchPlan:
    """Build chronological expanding folds before a fixed final 365-day holdout."""
    if not isinstance(dataset_range, TimeRange):
        raise ManifestError("dataset_time_range_required")
    selected = protocol or ResearchProtocol()
    for value in (lookback_days, max_holding_days):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ManifestError("nonnegative_information_horizon_required")
    information_gap = max(lookback_days, max_holding_days)
    holdout = TimeRange(
        dataset_range.end - timedelta(days=selected.holdout_days),
        dataset_range.end,
    )
    first_oos_start = (
        dataset_range.start
        + timedelta(days=selected.minimum_train_days)
        + timedelta(days=information_gap)
    )
    folds: list[WalkForwardFold] = []
    oos_start = first_oos_start
    while oos_start + timedelta(days=selected.oos_days) <= holdout.start:
        train_end = oos_start - timedelta(days=information_gap)
        oos = TimeRange(oos_start, oos_start + timedelta(days=selected.oos_days))
        folds.append(
            WalkForwardFold(
                index=len(folds),
                train=TimeRange(dataset_range.start, train_end),
                oos=oos,
                selection_frozen_at=train_end,
                purge_days=information_gap,
                embargo_days=information_gap,
                embargo_until=oos.end + timedelta(days=information_gap),
            )
        )
        oos_start += timedelta(days=selected.step_days)
    if len(folds) < selected.minimum_folds:
        raise ManifestError("insufficient_walk_forward_folds")
    return ResearchPlan(protocol=selected, folds=tuple(folds), holdout=holdout)
