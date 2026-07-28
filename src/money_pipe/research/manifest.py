"""Immutable RFC 8785-compatible research manifests and hash verification."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import canonical_decimal_text, ensure_utc

_SAFE_INTEGER_LIMIT = (1 << 53) - 1
_MARKET = re.compile(r"[A-Z0-9]{2,32}_[A-Z0-9]{2,16}\Z")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


class ManifestError(ValueError):
    """Fail-closed research input or immutable-evidence violation."""


class MarketKind(StrEnum):
    """Research market history policy."""

    SPOT = "SPOT"
    PERPETUAL = "PERPETUAL"


@dataclass(frozen=True, slots=True)
class TimeRange:
    """UTC half-open interval."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        _require_utc(self.start)
        _require_utc(self.end)
        if self.start >= self.end:
            raise ManifestError("nonempty_time_range_required")

    def payload(self) -> dict[str, str]:
        return {"end": _datetime_text(self.end), "start": _datetime_text(self.start)}


@dataclass(frozen=True, slots=True)
class DatasetFile:
    """One ordered immutable file entry in a dataset snapshot."""

    path: str
    byte_length: int
    sha256: str
    row_count: int
    schema_fingerprint: str
    event_time_start: datetime
    event_time_end: datetime
    available_at_start: datetime
    available_at_end: datetime

    def __post_init__(self) -> None:
        if (
            not isinstance(self.path, str)
            or not self.path
            or self.path.startswith(("/", "\\"))
            or "\\" in self.path
            or any(part in {"", ".", ".."} for part in self.path.split("/"))
        ):
            raise ManifestError("canonical_relative_dataset_path_required")
        _require_nonnegative_int(self.byte_length, "nonnegative_byte_length_required")
        _require_nonnegative_int(self.row_count, "nonnegative_row_count_required")
        _require_hash(self.sha256)
        _require_hash(self.schema_fingerprint)
        event_range = TimeRange(self.event_time_start, self.event_time_end)
        available_range = TimeRange(self.available_at_start, self.available_at_end)
        if available_range.end < event_range.start:
            raise ManifestError("invalid_knowledge_time_range")

    def payload(self) -> dict[str, object]:
        return {
            "available_at": TimeRange(
                self.available_at_start,
                self.available_at_end,
            ).payload(),
            "byte_length": self.byte_length,
            "event_time": TimeRange(
                self.event_time_start,
                self.event_time_end,
            ).payload(),
            "path": self.path,
            "row_count": self.row_count,
            "schema_fingerprint": self.schema_fingerprint,
            "sha256": self.sha256,
        }


@dataclass(frozen=True, slots=True)
class DatasetManifest:
    """Content-addressed, ordered dataset snapshot."""

    source: str
    market: str
    market_kind: MarketKind
    cutoff_at: datetime
    files: tuple[DatasetFile, ...]
    ingestion_commit: str
    image_digest: str
    writer: str
    writer_version: str
    writer_options: tuple[str, ...]
    timezone: str
    parent_hash: str | None = None
    schema_version: str = "DATASET_MANIFEST_V1"

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source:
            raise ManifestError("dataset_source_required")
        if not isinstance(self.market, str) or _MARKET.fullmatch(self.market) is None:
            raise ManifestError("canonical_market_required")
        if not isinstance(self.market_kind, MarketKind):
            raise ManifestError("market_kind_required")
        _require_utc(self.cutoff_at)
        if not isinstance(self.files, tuple) or not self.files:
            raise ManifestError("ordered_dataset_files_required")
        if not all(isinstance(entry, DatasetFile) for entry in self.files):
            raise ManifestError("ordered_dataset_files_required")
        paths = tuple(entry.path for entry in self.files)
        if len(paths) != len(set(paths)):
            raise ManifestError("duplicate_dataset_file_path")
        _require_hash(self.ingestion_commit)
        _require_hash(self.image_digest)
        if self.parent_hash is not None:
            _require_hash(self.parent_hash)
        for value in (self.writer, self.writer_version, self.schema_version):
            if not isinstance(value, str) or _VERSION.fullmatch(value) is None:
                raise ManifestError("canonical_manifest_version_required")
        if (
            not isinstance(self.writer_options, tuple)
            or not all(isinstance(option, str) and option for option in self.writer_options)
            or len(set(self.writer_options)) != len(self.writer_options)
        ):
            raise ManifestError("canonical_writer_options_required")
        if self.timezone != "UTC":
            raise ManifestError("utc_manifest_timezone_required")
        if any(entry.event_time_end > self.cutoff_at for entry in self.files):
            raise ManifestError("dataset_event_after_cutoff")

    @property
    def dataset_id(self) -> str:
        return canonical_hash(self.payload())

    def payload(self) -> dict[str, object]:
        return {
            "cutoff_at": _datetime_text(self.cutoff_at),
            "files": [entry.payload() for entry in self.files],
            "image_digest": self.image_digest,
            "ingestion_commit": self.ingestion_commit,
            "market": self.market,
            "market_kind": self.market_kind.value,
            "parent_hash": self.parent_hash,
            "schema_version": self.schema_version,
            "source": self.source,
            "timezone": self.timezone,
            "writer": {
                "name": self.writer,
                "options": list(self.writer_options),
                "version": self.writer_version,
            },
        }


@dataclass(frozen=True, slots=True)
class EvaluationManifest:
    """Immutable scoring boundaries and all version/hash bindings."""

    dataset_id: str
    strategy_hash: str
    risk_policy_hash: str
    risk_policy_version: str
    cost_model_hash: str
    cost_model_version: str
    engine_version: str
    oos_segments: tuple[TimeRange, ...]
    holdout: TimeRange
    purge_days: int
    embargo_days: int
    normalized_capital: Decimal
    starts_flat: bool
    ends_flat: bool
    schema_version: str = "EVALUATION_MANIFEST_V1"

    def __post_init__(self) -> None:
        for value in (
            self.dataset_id,
            self.strategy_hash,
            self.risk_policy_hash,
            self.cost_model_hash,
        ):
            _require_hash(value)
        for value in (
            self.risk_policy_version,
            self.cost_model_version,
            self.engine_version,
            self.schema_version,
        ):
            if not isinstance(value, str) or _VERSION.fullmatch(value) is None:
                raise ManifestError("canonical_evaluation_version_required")
        if not isinstance(self.oos_segments, tuple) or not self.oos_segments:
            raise ManifestError("oos_segments_required")
        if not all(isinstance(segment, TimeRange) for segment in self.oos_segments):
            raise ManifestError("oos_segments_required")
        ordered = tuple(sorted(self.oos_segments, key=lambda segment: segment.start))
        if ordered != self.oos_segments:
            raise ManifestError("ordered_oos_segments_required")
        if any(left.end > right.start for left, right in zip(ordered, ordered[1:], strict=False)):
            raise ManifestError("overlapping_oos_segments_forbidden")
        if ordered[-1].end > self.holdout.start:
            raise ManifestError("holdout_overlap_forbidden")
        _require_nonnegative_int(self.purge_days, "nonnegative_purge_days_required")
        _require_nonnegative_int(self.embargo_days, "nonnegative_embargo_days_required")
        _require_positive_decimal(self.normalized_capital)
        if self.starts_flat is not True or self.ends_flat is not True:
            raise ManifestError("flat_scoring_boundaries_required")

    @property
    def evaluation_id(self) -> str:
        return canonical_hash(self.payload())

    def payload(self) -> dict[str, object]:
        return {
            "cost_model": {
                "hash": self.cost_model_hash,
                "version": self.cost_model_version,
            },
            "dataset_id": self.dataset_id,
            "embargo_days": self.embargo_days,
            "ends_flat": self.ends_flat,
            "engine_version": self.engine_version,
            "holdout": self.holdout.payload(),
            "normalized_capital": canonical_decimal_text(self.normalized_capital),
            "oos_segments": [segment.payload() for segment in self.oos_segments],
            "purge_days": self.purge_days,
            "risk_policy": {
                "hash": self.risk_policy_hash,
                "version": self.risk_policy_version,
            },
            "schema_version": self.schema_version,
            "starts_flat": self.starts_flat,
            "strategy_hash": self.strategy_hash,
        }


def canonical_json_bytes(value: object) -> bytes:
    """Encode exact JSON-domain values with RFC 8785 key ordering and whitespace."""
    return _canonical_json_text(value).encode("utf-8")


def canonical_hash(value: object) -> str:
    """Return a canonical SHA-256 content reference."""
    return f"sha256:{hashlib.sha256(canonical_json_bytes(value)).hexdigest()}"


def verify_manifest(manifest: DatasetManifest, expected_dataset_id: str) -> str:
    """Recompute and compare a dataset root hash without trusting persisted identity."""
    if not isinstance(manifest, DatasetManifest):
        raise ManifestError("dataset_manifest_required")
    _require_hash(expected_dataset_id)
    actual = manifest.dataset_id
    if actual != expected_dataset_id:
        raise ManifestError("manifest_hash_mismatch")
    return actual


def _canonical_json_text(value: object) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int) and not isinstance(value, bool):
        if abs(value) > _SAFE_INTEGER_LIMIT:
            raise ManifestError("rfc8785_exact_value_required")
        return str(value)
    if isinstance(value, str):
        _require_unicode_scalar_string(value)
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_canonical_json_text(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ManifestError("rfc8785_string_key_required")
        keys = list(value)
        for key in keys:
            _require_unicode_scalar_string(key)
        keys.sort(key=_utf16_sort_key)
        return (
            "{"
            + ",".join(
                f"{_canonical_json_text(key)}:{_canonical_json_text(value[key])}"
                for key in keys
            )
            + "}"
        )
    raise ManifestError("rfc8785_exact_value_required")


def _utf16_sort_key(value: str) -> bytes:
    return value.encode("utf-16-be")


def _require_unicode_scalar_string(value: str) -> None:
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise ManifestError("rfc8785_unicode_scalar_required")


def _require_utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except (TypeError, ValueError) as exc:
        raise ManifestError("utc_datetime_required") from exc


def _datetime_text(value: datetime) -> str:
    _require_utc(value)
    return value.isoformat().replace("+00:00", "Z")


def _require_hash(value: str) -> None:
    if not isinstance(value, str) or not is_canonical_sha256_reference(value):
        raise ManifestError("canonical_sha256_reference_required")


def _require_nonnegative_int(value: int, code: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ManifestError(code)


def _require_positive_decimal(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ManifestError("positive_finite_decimal_required")

