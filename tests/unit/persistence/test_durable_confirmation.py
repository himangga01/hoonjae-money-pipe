"""재시작 가능한 Telegram 확인·주문 단일 트랜잭션 테스트.

---

AI-Structured English:
- Duplicate receipts reuse the same preview and deterministic nonce.
- Confirmation consumption and order persistence commit or roll back together.
- Lost commit acknowledgements are recovered by durable receipt/preview identity.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy.exc import SQLAlchemyError
from tests.unit.execution.test_pre_send import _envelope
from tests.unit.persistence.test_durable_manual_uow import _intent, _plan_messages

from money_pipe.control.confirmation import (
    Confirmation,
    ConfirmationStatus,
    HmacConfirmationNonceIssuer,
    confirmation_nonce_hash,
)
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.persistence.confirmation import (
    ConfirmAndPersistCommand,
    DurableManualPreview,
    PersistDisposition,
    ReceiptOutcome,
    SqlAlchemyManualCommandUnitOfWork,
    TelegramUpdateReceipt,
)
from money_pipe.persistence.models import (
    AuditEventRow,
    ExecutionControlRow,
    ManualConfirmationRow,
    ManualPreviewRow,
    OrderIntentRow,
    OutboxMessageRow,
    RiskReservationRow,
    TelegramUpdateReceiptRow,
)

pytestmark = pytest.mark.unit


def _hash(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


class FakeTransaction:
    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.length = 0
        self.states: list[tuple[object, dict[str, object]]] = []

    async def __aenter__(self) -> None:
        self.length = len(self.session.rows)
        self.states = [
            (
                row,
                {
                    key: value
                    for key, value in vars(row).items()
                    if key != "_sa_instance_state"
                },
            )
            for row in self.session.rows
        ]

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        if exc_type is not None:
            for row, state in self.states:
                for key in tuple(vars(row)):
                    if key != "_sa_instance_state" and key not in state:
                        delattr(row, key)
                for key, value in state.items():
                    setattr(row, key, value)
            del self.session.rows[self.length :]
            return None
        if self.session.lose_commit_ack_once:
            self.session.lose_commit_ack_once = False
            raise SQLAlchemyError("commit acknowledgement lost")
        return None


class FakeSession:
    def __init__(self) -> None:
        self.rows: list[object] = []
        self.executed: list[object] = []
        self.fail_event_type: str | None = None
        self.lose_commit_ack_once = False

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        return None

    def begin(self) -> FakeTransaction:
        return FakeTransaction(self)

    def add(self, row: object) -> None:
        if (
            isinstance(row, AuditEventRow)
            and row.event_type == self.fail_event_type
        ):
            raise RuntimeError("injected audit failure")
        self.rows.append(row)

    async def execute(self, statement: object) -> None:
        self.executed.append(statement)

    async def flush(self) -> None:
        return None

    async def get(
        self,
        model: type[object],
        key: str,
        *,
        with_for_update: bool = False,
    ) -> object | None:
        del with_for_update
        primary = {
            ManualPreviewRow: "preview_id",
            OrderIntentRow: "intent_id",
        }.get(model)
        if primary is None:
            return None
        return next(
            (
                row
                for row in self.rows
                if isinstance(row, model) and getattr(row, primary) == key
            ),
            None,
        )

    async def scalar(self, statement: object) -> object | None:
        rendered = str(statement)
        parameters = set(statement.compile().params.values())  # type: ignore[attr-defined]
        if "max(telegram_update_receipt.update_id)" in rendered:
            values = [
                row.update_id
                for row in self.rows
                if isinstance(row, TelegramUpdateReceiptRow)
                and row.processing_state != "RECEIVED"
            ]
            return max(values) if values else None
        if "FROM telegram_update_receipt" in rendered:
            return next(
                (
                    row
                    for row in self.rows
                    if isinstance(row, TelegramUpdateReceiptRow)
                    and (
                        row.update_id in parameters
                        or row.telegram_receipt_ref in parameters
                        or (
                            row.callback_query_id is not None
                            and row.callback_query_id in parameters
                        )
                    )
                ),
                None,
            )
        if "FROM manual_preview" in rendered:
            return next(
                (
                    row
                    for row in self.rows
                    if isinstance(row, ManualPreviewRow)
                    and (
                        row.preview_id in parameters
                        or row.telegram_receipt_ref in parameters
                    )
                ),
                None,
            )
        if "FROM manual_confirmation" in rendered:
            return next(
                (
                    row
                    for row in self.rows
                    if isinstance(row, ManualConfirmationRow)
                    and (
                        row.preview_id in parameters
                        or row.nonce_hash in parameters
                        or row.telegram_receipt_ref in parameters
                    )
                ),
                None,
            )
        if "FROM execution_control" in rendered:
            return next(
                (
                    row
                    for row in self.rows
                    if isinstance(row, ExecutionControlRow)
                ),
                None,
            )
        if "FROM audit_event" in rendered:
            typed = [row for row in self.rows if isinstance(row, AuditEventRow)]
            filtered = [
                row
                for row in typed
                if not parameters
                or row.event_type in parameters
                or row.source_hash in parameters
            ]
            return (filtered or typed)[-1] if (filtered or typed) else None
        return None

    async def scalars(self, statement: object) -> tuple[object, ...]:
        rendered = str(statement)
        if "FROM risk_reservation" in rendered:
            return tuple(
                row for row in self.rows if isinstance(row, RiskReservationRow)
            )
        if "FROM audit_event" in rendered:
            return tuple(row for row in self.rows if isinstance(row, AuditEventRow))
        return ()


class FakeSessionFactory:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    def __call__(self) -> FakeSession:
        return self.session


def _fixture() -> tuple[
    FakeSession,
    SqlAlchemyManualCommandUnitOfWork,
    object,
    TelegramUpdateReceipt,
    DurableManualPreview,
    Confirmation,
    str,
]:
    envelope = _envelope()
    preview = envelope.preview
    session = FakeSession()
    unit = SqlAlchemyManualCommandUnitOfWork(
        cast(Any, FakeSessionFactory(session))
    )
    receipt = TelegramUpdateReceipt(
        update_id=10,
        update_kind="MESSAGE",
        callback_query_ref=None,
        telegram_receipt_ref=_hash("preview-receipt"),
        principal_ref=_hash("principal"),
        chat_ref=_hash("chat"),
        received_at=preview.created_at,
    )
    issuer = HmacConfirmationNonceIssuer(b"restart-stable-test-secret")
    nonce = issuer.issue(
        telegram_receipt_ref=receipt.telegram_receipt_ref,
        preview_id=preview.preview_id,
    )
    confirmation = Confirmation(
        preview_id=preview.preview_id,
        nonce_hash=confirmation_nonce_hash(nonce),
        preview_hash=preview.preview_hash,
        context_hash=preview.context_hash,
        telegram_receipt_ref=receipt.telegram_receipt_ref,
        expires_at=preview.expires_at,
        status=ConfirmationStatus.PENDING,
        confirmed_at=preview.created_at,
    )
    pending = DurableManualPreview(
        preview=preview,
        parser_result_hash=_hash("parser-result"),
        authority=envelope.authority,
        hashed_account=envelope.hashed_account,
        principal_ref=receipt.principal_ref,
        chat_ref=receipt.chat_ref,
    )
    return session, unit, envelope, receipt, pending, confirmation, nonce


def _command(
    envelope: Any,
    receipt: TelegramUpdateReceipt,
    confirmation: Confirmation,
) -> ConfirmAndPersistCommand:
    occurred_at = envelope.preview.created_at + timedelta(seconds=1)
    callback = TelegramUpdateReceipt(
        update_id=11,
        update_kind="CALLBACK_QUERY",
        callback_query_ref=confirmation.nonce_hash,
        telegram_receipt_ref=_hash("callback-receipt"),
        principal_ref=receipt.principal_ref,
        chat_ref=receipt.chat_ref,
        received_at=occurred_at,
    )
    return ConfirmAndPersistCommand(
        receipt=callback,
        preview_id=envelope.preview_id,
        nonce_hash=confirmation.nonce_hash,
        current_quote=envelope.preview.quote,
        current_context=envelope.preview.context,
        expected_authority=envelope.authority,
        intent=_intent(envelope),
        outboxes=_plan_messages(envelope),
        envelope=envelope,
        occurred_at=occurred_at,
    )


async def test_duplicate_receipt_reissues_nonce_without_plaintext_storage() -> None:
    session, unit, envelope, receipt, pending, confirmation, nonce = _fixture()

    first = await unit.issue_preview(
        receipt,
        pending,
        confirmation,
        source_hash=_hash("source"),
        recorded_at=envelope.preview.created_at,
    )
    row_count = len(session.rows)
    duplicate = await unit.issue_preview(
        receipt,
        pending,
        confirmation,
        source_hash=_hash("source"),
        recorded_at=envelope.preview.created_at,
    )
    restarted = HmacConfirmationNonceIssuer(b"restart-stable-test-secret")

    assert first.disposition is PersistDisposition.CREATED
    assert duplicate.disposition is PersistDisposition.EXISTING
    assert len(session.rows) == row_count
    assert restarted.issue(
        telegram_receipt_ref=receipt.telegram_receipt_ref,
        preview_id=envelope.preview_id,
    ) == nonce
    assert nonce not in {
        str(value)
        for row in session.rows
        for value in vars(row).values()
    }
    assert await unit.load_pending(envelope.preview_id) == pending


async def test_confirm_commits_confirmation_intent_outbox_audit_and_offset_atomically() -> None:
    session, unit, envelope, receipt, pending, confirmation, _ = _fixture()
    await unit.issue_preview(
        receipt,
        pending,
        confirmation,
        source_hash=_hash("source"),
        recorded_at=envelope.preview.created_at,
    )
    command = _command(envelope, receipt, confirmation)

    created = await unit.confirm_and_persist(
        command,
        capability=_mint_order_authority(),
    )
    duplicate = await unit.confirm_and_persist(
        command,
        capability=_mint_order_authority(),
    )
    recovered = await unit.result_by_receipt_or_preview(
        telegram_receipt_ref=command.receipt.telegram_receipt_ref,
        preview_id=command.preview_id,
    )

    assert created.disposition is PersistDisposition.CREATED
    assert duplicate.disposition is PersistDisposition.EXISTING
    assert recovered is not None
    assert recovered.outcome is ReceiptOutcome.INTENT_PERSISTED
    assert recovered.intent_id == command.intent.intent_id
    persisted_confirmation = next(
        row for row in session.rows if isinstance(row, ManualConfirmationRow)
    )
    assert persisted_confirmation.state == ConfirmationStatus.CONSUMED.value
    assert persisted_confirmation.intent_id == command.intent.intent_id
    assert any(isinstance(row, OrderIntentRow) for row in session.rows)
    assert len(
        [row for row in session.rows if isinstance(row, OutboxMessageRow)]
    ) == len(command.outboxes)
    assert {
        row.event_type
        for row in session.rows
        if isinstance(row, AuditEventRow)
    } >= {"confirmation.consumed", "intent.persisted"}
    assert await unit.next_polling_offset() == command.receipt.update_id + 1


async def test_failed_confirm_transaction_leaves_pending_and_no_order_rows() -> None:
    session, unit, envelope, receipt, pending, confirmation, _ = _fixture()
    await unit.issue_preview(
        receipt,
        pending,
        confirmation,
        source_hash=_hash("source"),
        recorded_at=envelope.preview.created_at,
    )
    session.fail_event_type = "intent.persisted"

    with pytest.raises(RuntimeError, match="injected audit failure"):
        await unit.confirm_and_persist(
            _command(envelope, receipt, confirmation),
            capability=_mint_order_authority(),
        )

    stored = next(
        row for row in session.rows if isinstance(row, ManualConfirmationRow)
    )
    assert stored.state == ConfirmationStatus.PENDING.value
    assert stored.intent_id is None
    assert not any(isinstance(row, OrderIntentRow) for row in session.rows)
    assert not any(isinstance(row, OutboxMessageRow) for row in session.rows)


async def test_lost_confirm_commit_ack_is_recovered_by_receipt_and_preview() -> None:
    session, unit, envelope, receipt, pending, confirmation, _ = _fixture()
    await unit.issue_preview(
        receipt,
        pending,
        confirmation,
        source_hash=_hash("source"),
        recorded_at=envelope.preview.created_at,
    )
    command = _command(envelope, receipt, confirmation)
    session.lose_commit_ack_once = True

    result = await unit.confirm_and_persist(
        command,
        capability=_mint_order_authority(),
    )
    recovered = await unit.result_by_receipt_or_preview(
        telegram_receipt_ref=command.receipt.telegram_receipt_ref,
        preview_id=command.preview_id,
    )

    assert result.disposition is PersistDisposition.OUTCOME_UNKNOWN
    assert recovered is not None
    assert recovered.outcome is ReceiptOutcome.INTENT_PERSISTED
    assert recovered.intent_id == command.intent.intent_id
