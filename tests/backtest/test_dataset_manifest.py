"""연구 데이터 manifest와 point-in-time 불변식 테스트."""

from datetime import UTC, datetime
from hashlib import sha256

import pytest

from money_pipe.research.dataset import (
    MarketKind,
    PointInTimeRecord,
    build_history_window,
    select_point_in_time,
)
from money_pipe.research.manifest import (
    DatasetFile,
    DatasetManifest,
    ManifestError,
    canonical_json_bytes,
    verify_manifest,
)

HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"


def _at(year: int, month: int = 1, day: int = 1) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


def _file(path: str, digest: str) -> DatasetFile:
    return DatasetFile(
        path=path,
        byte_length=128,
        sha256=digest,
        row_count=24,
        schema_fingerprint=HASH_A,
        event_time_start=_at(2025),
        event_time_end=_at(2025, 1, 2),
        available_at_start=_at(2025),
        available_at_end=_at(2025, 1, 2),
    )


def _manifest(files: tuple[DatasetFile, ...]) -> DatasetManifest:
    return DatasetManifest(
        source="gate",
        market="BTC_USDT",
        market_kind=MarketKind.SPOT,
        cutoff_at=_at(2026),
        files=files,
        ingestion_commit=HASH_A,
        image_digest=HASH_B,
        writer="duckdb",
        writer_version="1.5.4",
        writer_options=("data_page_v2", "zstd"),
        timezone="UTC",
        parent_hash=None,
    )


def test_rfc8785_canonical_bytes_are_ordered_before_sha256() -> None:
    expected = b'{"a":[true,null,"\xed\x95\x9c"],"z":1}'

    canonical = canonical_json_bytes({"z": 1, "a": [True, None, "한"]})

    assert canonical == expected
    assert sha256(canonical).hexdigest() == (
        "57980f8dfee082cf644cd169e8b75c3e5ff703b2c677f058b6e4934ba5590196"
    )


def test_manifest_preserves_file_order_and_verifies_content_hash() -> None:
    first = _manifest((_file("btc/2025-01.parquet", HASH_A), _file("btc/2025-02.parquet", HASH_B)))
    second = _manifest(tuple(reversed(first.files)))

    assert first.dataset_id != second.dataset_id
    assert verify_manifest(first, first.dataset_id) == first.dataset_id
    with pytest.raises(ManifestError, match="manifest_hash_mismatch"):
        verify_manifest(first, second.dataset_id)


def test_spot_history_is_exactly_the_latest_seven_calendar_years() -> None:
    window = build_history_window(
        symbol="BTC_USDT",
        market_kind=MarketKind.SPOT,
        cutoff_at=_at(2026, 3, 1),
        earliest_available_at=_at(2017),
    )

    assert window.start == _at(2019, 3, 1)
    assert window.end == _at(2026, 3, 1)


def test_perpetual_history_starts_at_the_real_listing_and_rejects_synthetic_rows() -> None:
    listing = _at(2021, 5, 17)
    window = build_history_window(
        symbol="ETH_USDT",
        market_kind=MarketKind.PERPETUAL,
        cutoff_at=_at(2026),
        earliest_available_at=listing,
        actual_listing_at=listing,
    )

    assert window.start == listing
    with pytest.raises(ManifestError, match="synthetic_perpetual_history_forbidden"):
        build_history_window(
            symbol="ETH_USDT",
            market_kind=MarketKind.PERPETUAL,
            cutoff_at=_at(2026),
            earliest_available_at=_at(2020),
            actual_listing_at=listing,
        )


def test_point_in_time_selection_never_uses_future_available_metadata() -> None:
    records = (
        PointInTimeRecord(
            effective_at=_at(2025, 1, 1),
            available_at=_at(2025, 1, 1),
            payload_hash=HASH_A,
        ),
        PointInTimeRecord(
            effective_at=_at(2025, 1, 2),
            available_at=_at(2025, 1, 4),
            payload_hash=HASH_B,
        ),
    )

    selected = select_point_in_time(records, decision_at=_at(2025, 1, 3))

    assert selected.payload_hash == HASH_A
    with pytest.raises(ManifestError, match="point_in_time_metadata_unavailable"):
        select_point_in_time(records[1:], decision_at=_at(2025, 1, 3))


@pytest.mark.parametrize("value", [1.0, float("nan"), {"bad": 1.5}])
def test_manifest_canonicalization_rejects_binary_float_inputs(value: object) -> None:
    with pytest.raises(ManifestError, match="rfc8785_exact_value_required"):
        canonical_json_bytes(value)
