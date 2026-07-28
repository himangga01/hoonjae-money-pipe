"""Market-history cutoffs and point-in-time metadata selection."""

from dataclasses import dataclass
from datetime import datetime

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc
from money_pipe.research.manifest import ManifestError, MarketKind, TimeRange


@dataclass(frozen=True, slots=True)
class HistoryWindow:
    """Actual, non-synthetic history admitted to one evaluation."""

    symbol: str
    market_kind: MarketKind
    start: datetime
    end: datetime
    actual_listing_at: datetime | None

    @property
    def time_range(self) -> TimeRange:
        return TimeRange(self.start, self.end)


@dataclass(frozen=True, slots=True)
class PointInTimeRecord:
    """Content-addressed metadata with event and knowledge timestamps."""

    effective_at: datetime
    available_at: datetime
    payload_hash: str

    def __post_init__(self) -> None:
        _utc(self.effective_at)
        _utc(self.available_at)
        if not is_canonical_sha256_reference(self.payload_hash):
            raise ManifestError("canonical_sha256_reference_required")


def build_history_window(
    *,
    symbol: str,
    market_kind: MarketKind,
    cutoff_at: datetime,
    earliest_available_at: datetime,
    actual_listing_at: datetime | None = None,
) -> HistoryWindow:
    """Apply VR-001/VR-002 cutoffs without fabricating unavailable history."""
    _utc(cutoff_at)
    _utc(earliest_available_at)
    if earliest_available_at >= cutoff_at:
        raise ManifestError("nonempty_history_required")
    if not isinstance(market_kind, MarketKind):
        raise ManifestError("market_kind_required")
    if market_kind is MarketKind.SPOT:
        if actual_listing_at is not None:
            _utc(actual_listing_at)
        desired_start = _subtract_calendar_years(cutoff_at, 7)
        if earliest_available_at > desired_start:
            raise ManifestError("seven_year_spot_history_unavailable")
        return HistoryWindow(
            symbol=symbol,
            market_kind=market_kind,
            start=desired_start,
            end=cutoff_at,
            actual_listing_at=actual_listing_at,
        )
    if actual_listing_at is None:
        raise ManifestError("perpetual_listing_time_required")
    _utc(actual_listing_at)
    if earliest_available_at < actual_listing_at:
        raise ManifestError("synthetic_perpetual_history_forbidden")
    if earliest_available_at != actual_listing_at:
        raise ManifestError("maximum_perpetual_history_required")
    if actual_listing_at >= cutoff_at:
        raise ManifestError("perpetual_not_listed_at_cutoff")
    return HistoryWindow(
        symbol=symbol,
        market_kind=market_kind,
        start=actual_listing_at,
        end=cutoff_at,
        actual_listing_at=actual_listing_at,
    )


def select_point_in_time(
    records: tuple[PointInTimeRecord, ...],
    *,
    decision_at: datetime,
) -> PointInTimeRecord:
    """Choose the latest effective record that was actually known at decision time."""
    _utc(decision_at)
    if not isinstance(records, tuple) or not all(
        isinstance(record, PointInTimeRecord) for record in records
    ):
        raise ManifestError("point_in_time_records_required")
    eligible = tuple(
        record
        for record in records
        if record.effective_at <= decision_at and record.available_at <= decision_at
    )
    if not eligible:
        raise ManifestError("point_in_time_metadata_unavailable")
    return max(eligible, key=lambda record: (record.effective_at, record.available_at))


def assert_point_in_time(
    record: PointInTimeRecord,
    *,
    decision_at: datetime,
) -> None:
    """Reject a caller-provided metadata record that leaked future knowledge."""
    selected = select_point_in_time((record,), decision_at=decision_at)
    if selected is not record:
        raise ManifestError("point_in_time_metadata_unavailable")


def _subtract_calendar_years(value: datetime, years: int) -> datetime:
    try:
        return value.replace(year=value.year - years)
    except ValueError:
        return value.replace(year=value.year - years, day=28)


def _utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except (TypeError, ValueError) as exc:
        raise ManifestError("utc_datetime_required") from exc

