"""호출자 트랜잭션을 사용하는 SQL 감사 체인 writer 테스트.

---

AI-Structured English:
- The writer locks and advances the durable tail without committing.
- Causal parents must already be present at or before the locked tail.
"""

from datetime import UTC, datetime
from typing import Any, cast

import pytest

from money_pipe.audit.models import AuditEventDraft
from money_pipe.persistence.audit import AuditPersistenceError, SqlAlchemyAuditWriter
from money_pipe.persistence.models import AuditEventRow

pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 17, 3, 0, tzinfo=UTC)
HASH_A = "sha256:" + "a" * 64


class FakeAuditSession:
    def __init__(self) -> None:
        self.rows: list[AuditEventRow] = []
        self.executed: list[object] = []
        self.flushes = 0
        self.parents_override: tuple[AuditEventRow, ...] | None = None
        self.tail_override: AuditEventRow | None | object = _UNSET

    async def execute(self, statement: object) -> None:
        self.executed.append(statement)

    async def scalar(self, statement: object) -> AuditEventRow | None:
        if self.tail_override is not _UNSET:
            return cast(AuditEventRow | None, self.tail_override)
        return self.rows[-1] if self.rows else None

    async def scalars(self, statement: object) -> tuple[AuditEventRow, ...]:
        if self.parents_override is not None:
            return self.parents_override
        return tuple(self.rows)

    def add(self, row: AuditEventRow) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        self.flushes += 1


_UNSET = object()


def _draft(
    event_type: str,
    *,
    parents: tuple[str, ...] = (),
) -> AuditEventDraft:
    return AuditEventDraft(
        event_type=event_type,
        entity_ref="intent:018f1e2d-3c4b-7a69-b002-000000000001",
        redacted_payload_ref=None,
        source_hash=HASH_A,
        causal_parent_refs=parents,
        evidence_refs=(HASH_A,),
        occurred_at=NOW,
    )


async def test_sql_audit_writer_uses_callers_transaction_and_locks_tail() -> None:
    session = FakeAuditSession()
    writer = SqlAlchemyAuditWriter()

    first = await writer.append(
        cast(Any, session),
        _draft("preview.issued"),
        recorded_at=NOW,
    )
    second = await writer.append(
        cast(Any, session),
        _draft("confirmation.consumed", parents=(first.event_hash,)),
        recorded_at=NOW,
    )

    assert (first.sequence, second.sequence) == (1, 2)
    assert second.previous_hash == first.event_hash
    assert len(session.executed) == 2
    assert session.flushes == 2
    assert [row.event_hash for row in session.rows] == [
        first.event_hash,
        second.event_hash,
    ]


async def test_sql_audit_writer_rejects_missing_or_later_causal_parent() -> None:
    writer = SqlAlchemyAuditWriter()
    missing = FakeAuditSession()

    with pytest.raises(AuditPersistenceError, match="causal_parent_not_committed"):
        await writer.append(
            cast(Any, missing),
            _draft("confirmation.consumed", parents=(HASH_A,)),
            recorded_at=NOW,
        )

    base = FakeAuditSession()
    tail = await writer.append(
        cast(Any, base),
        _draft("preview.issued"),
        recorded_at=NOW,
    )
    later = AuditEventRow(
        audit_event_id="018f1e2d-3c4b-7a69-c001-000000000002",
        sequence=tail.sequence + 1,
        previous_hash=tail.event_hash,
        event_hash=HASH_A,
        event_type="later.event",
        entity_ref="intent:018f1e2d-3c4b-7a69-b002-000000000001",
        redacted_payload_ref=None,
        source_hash=HASH_A,
        causal_parent_refs=[],
        evidence_refs=[HASH_A],
        occurred_at=NOW,
        recorded_at=NOW,
    )
    base.tail_override = base.rows[0]
    base.parents_override = (later,)

    with pytest.raises(AuditPersistenceError, match="causal_parent_after_tail"):
        await writer.append(
            cast(Any, base),
            _draft("confirmation.consumed", parents=(HASH_A,)),
            recorded_at=NOW,
        )
