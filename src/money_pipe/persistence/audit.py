"""감사 이벤트를 호출자의 데이터베이스 트랜잭션에 원자적으로 추가한다.

---

AI-Structured English:
- The caller owns the SQLAlchemy transaction.
- A transaction advisory lock serializes the global audit tail.
- Every causal parent must already exist before the new event.
- The writer never commits or opens an independent session.
"""

from __future__ import annotations

from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from money_pipe.audit.chain import GENESIS_HASH, build_audit_event
from money_pipe.audit.models import AuditEvent, AuditEventDraft
from money_pipe.domain.values import ensure_utc
from money_pipe.persistence.models import AuditEventRow

_AUDIT_LOCK_KEY = 0x4D_50_41_55_44_49_54


class AuditPersistenceError(ValueError):
    """A safe audit-chain persistence failure."""


class SqlAlchemyAuditWriter:
    """Append to the durable audit chain inside the caller's transaction."""

    async def append(
        self,
        session: AsyncSession,
        draft: AuditEventDraft,
        *,
        recorded_at: datetime,
    ) -> AuditEvent:
        if session is None or not isinstance(draft, AuditEventDraft):
            raise AuditPersistenceError("audit_session_and_draft_required")
        try:
            ensure_utc(recorded_at)
        except TypeError, ValueError:
            raise AuditPersistenceError("utc_recorded_at_required") from None

        await session.execute(select(func.pg_advisory_xact_lock(_AUDIT_LOCK_KEY)))
        tail = await session.scalar(
            select(AuditEventRow)
            .order_by(AuditEventRow.sequence.desc())
            .with_for_update()
            .limit(1)
        )
        if draft.causal_parent_refs:
            parents = tuple(
                await session.scalars(
                    select(AuditEventRow).where(
                        AuditEventRow.event_hash.in_(draft.causal_parent_refs)
                    )
                )
            )
            if not set(draft.causal_parent_refs).issubset(
                {row.event_hash for row in parents}
            ):
                raise AuditPersistenceError("causal_parent_not_committed")
            if tail is None or any(row.sequence > tail.sequence for row in parents):
                raise AuditPersistenceError("causal_parent_after_tail")

        event = build_audit_event(
            sequence=1 if tail is None else tail.sequence + 1,
            previous_hash=GENESIS_HASH if tail is None else tail.event_hash,
            draft=draft,
            recorded_at=recorded_at,
        )
        session.add(
            AuditEventRow(
                audit_event_id=str(
                    uuid5(
                        NAMESPACE_URL,
                        "money-pipe:audit-event:" + event.event_hash,
                    )
                ),
                sequence=event.sequence,
                previous_hash=event.previous_hash,
                event_hash=event.event_hash,
                event_type=event.event_type,
                entity_ref=event.entity_ref,
                redacted_payload_ref=event.redacted_payload_ref,
                source_hash=event.source_hash,
                causal_parent_refs=list(event.causal_parent_refs),
                evidence_refs=list(event.evidence_refs),
                occurred_at=event.occurred_at,
                recorded_at=event.recorded_at,
            )
        )
        await session.flush()
        return event
