"""Integrity-verified audit reads, exports, and payload-free monthly archives."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from money_pipe.audit.chain import AuditChain
from money_pipe.audit.emitter import CausalAuditEmitter
from money_pipe.audit.models import AuditEvent, Tombstone
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc


class AuditExportError(SafeDomainError):
    """An audit period, archive, or export request is invalid."""


@dataclass(frozen=True, slots=True)
class AuditPeriodRead:
    """Integrity-verified immutable rows selected for an explicit period."""

    start: datetime
    end: datetime
    events: tuple[AuditEvent, ...]
    integrity_verified: bool
    read_hash: str


@dataclass(frozen=True, slots=True)
class AuditExport:
    """Payload-free export metadata and immutable event references."""

    start: datetime
    end: datetime
    events: tuple[AuditEvent, ...]
    integrity_verified: bool
    export_hash: str


@dataclass(frozen=True, slots=True)
class MonthlyAuditArchive:
    """Seven-year content-addressed archive with no TTL payload body."""

    period_start: datetime
    period_end: datetime
    event_hashes: tuple[str, ...]
    tombstone_hashes: tuple[str, ...]
    archive_hash: str
    created_at: datetime
    retained_until: datetime
    payloads_included: bool = False


class AuditExporter:
    """Verify the full chain before selection and self-audit every access."""

    __slots__ = ("_chain", "_emitter")

    def __init__(self, *, chain: AuditChain, emitter: CausalAuditEmitter) -> None:
        self._chain = chain
        self._emitter = emitter

    def read_period(
        self,
        *,
        start: datetime,
        end: datetime,
        actor_ref: str,
        occurred_at: datetime,
    ) -> AuditPeriodRead:
        selected, period_hash = self._select(start=start, end=end, purpose="READ")
        parent = () if not self._chain.events else (self._chain.head,)
        self._emitter.emit(
            event_type="audit.read",
            entity_ref=actor_ref,
            redacted_payload_ref=None,
            source_hash=None,
            causal_parent_refs=parent,
            evidence_refs=(period_hash,),
            occurred_at=occurred_at,
            recorded_at=occurred_at,
        )
        return AuditPeriodRead(
            start=ensure_utc(start),
            end=ensure_utc(end),
            events=selected,
            integrity_verified=True,
            read_hash=period_hash,
        )

    def export_period(
        self,
        *,
        start: datetime,
        end: datetime,
        actor_ref: str,
        occurred_at: datetime,
    ) -> AuditExport:
        selected, period_hash = self._select(start=start, end=end, purpose="EXPORT")
        parent = () if not self._chain.events else (self._chain.head,)
        self._emitter.emit(
            event_type="audit.exported",
            entity_ref=actor_ref,
            redacted_payload_ref=None,
            source_hash=None,
            causal_parent_refs=parent,
            evidence_refs=(period_hash,),
            occurred_at=occurred_at,
            recorded_at=occurred_at,
        )
        return AuditExport(
            start=ensure_utc(start),
            end=ensure_utc(end),
            events=selected,
            integrity_verified=True,
            export_hash=period_hash,
        )

    def _select(
        self,
        *,
        start: datetime,
        end: datetime,
        purpose: str,
    ) -> tuple[tuple[AuditEvent, ...], str]:
        period_start, period_end = _period(start, end)
        self._chain.verify()
        selected = tuple(
            event
            for event in self._chain.events
            if period_start <= event.occurred_at < period_end
        )
        canonical = json.dumps(
            (
                f"AUDIT_{purpose}_V1",
                period_start.isoformat(),
                period_end.isoformat(),
                [event.event_hash for event in selected],
            ),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("ascii")
        return selected, "sha256:" + hashlib.sha256(canonical).hexdigest()


class MonthlyAuditArchiver:
    """Build content-addressed seven-year archives from reference-only records."""

    def build(
        self,
        *,
        events: tuple[AuditEvent, ...],
        tombstones: tuple[Tombstone, ...],
        period_start: datetime,
        period_end: datetime,
        created_at: datetime,
    ) -> MonthlyAuditArchive:
        start, end = _period(period_start, period_end)
        created = ensure_utc(created_at)
        if not isinstance(events, tuple) or any(not isinstance(item, AuditEvent) for item in events):
            raise AuditExportError("audit_archive_events_required")
        if not isinstance(tombstones, tuple) or any(
            not isinstance(item, Tombstone) for item in tombstones
        ):
            raise AuditExportError("audit_archive_tombstones_required")
        event_hashes = tuple(event.event_hash for event in events)
        tombstone_hashes = tuple(item.tombstone_hash for item in tombstones)
        canonical = json.dumps(
            (
                "MONTHLY_AUDIT_ARCHIVE_V1",
                start.isoformat(),
                end.isoformat(),
                event_hashes,
                tombstone_hashes,
            ),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("ascii")
        return MonthlyAuditArchive(
            period_start=start,
            period_end=end,
            event_hashes=event_hashes,
            tombstone_hashes=tombstone_hashes,
            archive_hash="sha256:" + hashlib.sha256(canonical).hexdigest(),
            created_at=created,
            retained_until=_add_years(created, 7),
        )


def _period(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    try:
        period_start = ensure_utc(start)
        period_end = ensure_utc(end)
    except (TypeError, ValueError):
        raise AuditExportError("utc_audit_period_required") from None
    if period_end <= period_start:
        raise AuditExportError("positive_audit_period_required")
    return period_start, period_end


def _add_years(value: datetime, years: int) -> datetime:
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(month=2, day=28, year=value.year + years)
