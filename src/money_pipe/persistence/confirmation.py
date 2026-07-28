"""Telegram 수동 확인을 재시작 가능한 단일 트랜잭션으로 영속화한다.

---

AI-Structured English:
- Telegram receipts are idempotency and polling-watermark facts.
- Preview bytes, confirmation CAS, intent, reservation, orders, outbox, and audit
  mutations share the caller-owned SQL transaction.
- Plain callback nonces are never persisted.
- Unknown commit outcomes are recovered by receipt, preview, and nonce hashes.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_pipe.audit.models import AuditEventDraft
from money_pipe.config import is_canonical_sha256_reference
from money_pipe.control.confirmation import (
    Confirmation,
    ConfirmationStatus,
    confirmation_nonce_hash,
    validate_confirmation,
)
from money_pipe.domain.values import ensure_utc
from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    require_order_authority,
)
from money_pipe.execution.gate_sender import build_manual_gate_plan
from money_pipe.execution.outbox import AuthorityEpochs, OutboxMessage
from money_pipe.execution.pre_send import ManualPreSendEnvelope
from money_pipe.persistence.audit import SqlAlchemyAuditWriter
from money_pipe.persistence.models import (
    AuditEventRow,
    ManualConfirmationRow,
    ManualPreviewRow,
    OrderIntentRow,
    TelegramUpdateReceiptRow,
)
from money_pipe.persistence.repository import (
    OrderIntentRecord,
    PersistenceContractError,
    _save_intent_with_outbox_in_session,
    _validated_manual_gate_plan,
)
from money_pipe.risk.preview import OrderPreview, PreviewContext, Quote

_UPDATE_KIND = re.compile(r"[A-Z][A-Z0-9_]{0,31}\Z")
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


class DurableConfirmationError(ValueError):
    """A stable, secret-safe durable confirmation failure."""


class ReceiptOutcome(StrEnum):
    REJECTED = "REJECTED"
    PREVIEW_ISSUED = "PREVIEW_ISSUED"
    INTENT_PERSISTED = "INTENT_PERSISTED"


class PersistDisposition(StrEnum):
    CREATED = "CREATED"
    EXISTING = "EXISTING"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"


@dataclass(frozen=True, slots=True)
class TelegramUpdateReceipt:
    update_id: int
    update_kind: str
    callback_query_ref: str | None
    telegram_receipt_ref: str
    principal_ref: str
    chat_ref: str
    received_at: datetime

    def __post_init__(self) -> None:
        if (
            isinstance(self.update_id, bool)
            or not isinstance(self.update_id, int)
            or self.update_id < 0
            or not isinstance(self.update_kind, str)
            or _UPDATE_KIND.fullmatch(self.update_kind) is None
        ):
            raise DurableConfirmationError("canonical_telegram_update_required")
        for value in (
            self.telegram_receipt_ref,
            self.principal_ref,
            self.chat_ref,
        ):
            _require_hash(value, "canonical_telegram_reference_required")
        if self.callback_query_ref is not None:
            _require_hash(
                self.callback_query_ref,
                "canonical_callback_query_reference_required",
            )
        _require_utc(self.received_at)


@dataclass(frozen=True, slots=True)
class DurableManualPreview:
    preview: OrderPreview
    parser_result_hash: str
    authority: AuthorityEpochs
    hashed_account: str
    principal_ref: str
    chat_ref: str

    def __post_init__(self) -> None:
        if not isinstance(self.preview, OrderPreview):
            raise DurableConfirmationError("order_preview_required")
        _require_hash(self.parser_result_hash, "canonical_parser_result_hash_required")
        if not isinstance(self.authority, AuthorityEpochs):
            raise DurableConfirmationError("authority_epochs_required")
        for value in (
            self.hashed_account,
            self.principal_ref,
            self.chat_ref,
        ):
            _require_hash(value, "canonical_preview_reference_required")


@dataclass(frozen=True, slots=True)
class ConfirmAndPersistCommand:
    receipt: TelegramUpdateReceipt
    preview_id: str
    nonce_hash: str
    current_quote: Quote
    current_context: PreviewContext
    expected_authority: AuthorityEpochs
    intent: OrderIntentRecord
    outboxes: tuple[OutboxMessage, ...]
    envelope: ManualPreSendEnvelope
    occurred_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.receipt, TelegramUpdateReceipt):
            raise DurableConfirmationError("telegram_receipt_required")
        _require_uuid(self.preview_id, "canonical_preview_id_required")
        _require_hash(self.nonce_hash, "canonical_nonce_hash_required")
        if not isinstance(self.current_quote, Quote) or not isinstance(
            self.current_context,
            PreviewContext,
        ):
            raise DurableConfirmationError("current_confirmation_context_required")
        if not isinstance(self.expected_authority, AuthorityEpochs):
            raise DurableConfirmationError("authority_epochs_required")
        if not isinstance(self.intent, OrderIntentRecord):
            raise DurableConfirmationError("order_intent_record_required")
        if (
            not isinstance(self.outboxes, tuple)
            or not self.outboxes
            or not all(isinstance(row, OutboxMessage) for row in self.outboxes)
        ):
            raise DurableConfirmationError("manual_outboxes_required")
        if not isinstance(self.envelope, ManualPreSendEnvelope):
            raise DurableConfirmationError("manual_envelope_required")
        _require_utc(self.occurred_at)


@dataclass(frozen=True, slots=True)
class ReceiptResult:
    outcome: ReceiptOutcome
    preview_id: str | None
    intent_id: str | None


@dataclass(frozen=True, slots=True)
class IssuePreviewResult:
    disposition: PersistDisposition
    preview_id: str


@dataclass(frozen=True, slots=True)
class ConfirmAndPersistResult:
    disposition: PersistDisposition
    preview_id: str
    intent_id: str


class ManualCommandUnitOfWork(Protocol):
    async def reject_receipt(
        self,
        receipt: TelegramUpdateReceipt,
        *,
        source_hash: str,
        parser_result_hash: str,
        error_codes: tuple[str, ...],
        recorded_at: datetime,
    ) -> ReceiptResult: ...

    async def issue_preview(
        self,
        receipt: TelegramUpdateReceipt,
        pending: DurableManualPreview,
        confirmation: Confirmation,
        *,
        source_hash: str,
        recorded_at: datetime,
    ) -> IssuePreviewResult: ...

    async def load_pending(
        self,
        preview_id: str,
    ) -> DurableManualPreview | None: ...

    async def load_preview(
        self,
        preview_id: str,
    ) -> DurableManualPreview | None: ...

    async def confirm_and_persist(
        self,
        command: ConfirmAndPersistCommand,
        *,
        capability: OrderAuthorityCapability,
    ) -> ConfirmAndPersistResult: ...

    async def result_by_receipt_or_preview(
        self,
        *,
        telegram_receipt_ref: str,
        preview_id: str | None = None,
    ) -> ReceiptResult | None: ...

    async def next_polling_offset(self) -> int: ...


class SqlAlchemyManualCommandUnitOfWork:
    """PostgreSQL adapter for restart-safe Telegram manual commands."""

    __slots__ = ("_audit", "_sessions")

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        audit_writer: SqlAlchemyAuditWriter | None = None,
    ) -> None:
        self._sessions = sessions
        self._audit = audit_writer or SqlAlchemyAuditWriter()

    async def reject_receipt(
        self,
        receipt: TelegramUpdateReceipt,
        *,
        source_hash: str,
        parser_result_hash: str,
        error_codes: tuple[str, ...],
        recorded_at: datetime,
    ) -> ReceiptResult:
        _require_hash(source_hash, "canonical_source_hash_required")
        _require_hash(parser_result_hash, "canonical_parser_result_hash_required")
        _require_error_codes(error_codes)
        _require_utc(recorded_at)
        try:
            async with self._sessions() as session, session.begin():
                existing = await _receipt_by_identity(session, receipt)
                if existing is not None:
                    _require_matching_receipt(existing, receipt)
                    return await _receipt_result(session, existing)
                row = _receipt_row(
                    receipt,
                    processing_state=ReceiptOutcome.REJECTED.value,
                    committed_at=recorded_at,
                )
                session.add(row)
                await self._audit.append(
                    session,
                    AuditEventDraft(
                        event_type="telegram.receipt.rejected",
                        entity_ref=_receipt_entity(receipt.telegram_receipt_ref),
                        redacted_payload_ref=None,
                        source_hash=source_hash,
                        causal_parent_refs=(),
                        evidence_refs=(
                            parser_result_hash,
                            _error_codes_hash(error_codes),
                        ),
                        occurred_at=receipt.received_at,
                    ),
                    recorded_at=recorded_at,
                )
                return ReceiptResult(ReceiptOutcome.REJECTED, None, None)
        except SQLAlchemyError:
            raise DurableConfirmationError("receipt_persistence_outcome_unknown") from None

    async def issue_preview(
        self,
        receipt: TelegramUpdateReceipt,
        pending: DurableManualPreview,
        confirmation: Confirmation,
        *,
        source_hash: str,
        recorded_at: datetime,
    ) -> IssuePreviewResult:
        _require_hash(source_hash, "canonical_source_hash_required")
        _require_utc(recorded_at)
        _validate_preview_confirmation(receipt, pending, confirmation)
        try:
            async with self._sessions() as session, session.begin():
                existing = await _receipt_by_identity(session, receipt)
                if existing is not None:
                    _require_matching_receipt(existing, receipt)
                    result = await _receipt_result(session, existing)
                    if result.preview_id != pending.preview.preview_id:
                        raise DurableConfirmationError("receipt_preview_conflict")
                    return IssuePreviewResult(
                        PersistDisposition.EXISTING,
                        pending.preview.preview_id,
                    )
                session.add(
                    _receipt_row(
                        receipt,
                        processing_state=ReceiptOutcome.PREVIEW_ISSUED.value,
                        committed_at=recorded_at,
                    )
                )
                preview = pending.preview
                session.add(
                    ManualPreviewRow(
                        preview_id=preview.preview_id,
                        telegram_receipt_ref=receipt.telegram_receipt_ref,
                        preview_hash=preview.preview_hash,
                        parser_result_hash=pending.parser_result_hash,
                        canonical_preview=preview.to_canonical_bytes(),
                        execution_attestation_id=(
                            pending.authority.execution_attestation_id
                        ),
                        live_epoch=pending.authority.live_epoch,
                        risk_policy_epoch=pending.authority.risk_policy_epoch,
                        hashed_account=pending.hashed_account,
                        principal_ref=pending.principal_ref,
                        chat_ref=pending.chat_ref,
                        expires_at=preview.expires_at,
                        created_at=preview.created_at,
                    )
                )
                nonce_hash = _canonical_nonce_hash(confirmation.nonce_hash)
                session.add(
                    ManualConfirmationRow(
                        confirmation_id=str(
                            uuid5(
                                NAMESPACE_URL,
                                "money-pipe:manual-confirmation:"
                                f"{preview.preview_id}:{nonce_hash}",
                            )
                        ),
                        preview_id=preview.preview_id,
                        nonce_hash=nonce_hash,
                        telegram_receipt_ref=receipt.telegram_receipt_ref,
                        state=ConfirmationStatus.PENDING.value,
                        intent_id=None,
                        expires_at=confirmation.expires_at,
                        consumed_at=None,
                        created_at=confirmation.confirmed_at,
                        version=0,
                    )
                )
                receipt_event = await self._audit.append(
                    session,
                    AuditEventDraft(
                        event_type="telegram.receipt.accepted",
                        entity_ref=_receipt_entity(receipt.telegram_receipt_ref),
                        redacted_payload_ref=None,
                        source_hash=source_hash,
                        causal_parent_refs=(),
                        evidence_refs=(pending.parser_result_hash,),
                        occurred_at=receipt.received_at,
                    ),
                    recorded_at=recorded_at,
                )
                parser_event = await self._audit.append(
                    session,
                    AuditEventDraft(
                        event_type="parser.result.accepted",
                        entity_ref=_preview_entity(preview.preview_id),
                        redacted_payload_ref=None,
                        source_hash=pending.parser_result_hash,
                        causal_parent_refs=(receipt_event.event_hash,),
                        evidence_refs=(pending.parser_result_hash,),
                        occurred_at=preview.created_at,
                    ),
                    recorded_at=recorded_at,
                )
                await self._audit.append(
                    session,
                    AuditEventDraft(
                        event_type="preview.issued",
                        entity_ref=_preview_entity(preview.preview_id),
                        redacted_payload_ref=None,
                        source_hash=preview.preview_hash,
                        causal_parent_refs=(parser_event.event_hash,),
                        evidence_refs=(
                            preview.preview_hash,
                            pending.authority.execution_attestation_id,
                        ),
                        occurred_at=confirmation.confirmed_at,
                    ),
                    recorded_at=recorded_at,
                )
                return IssuePreviewResult(
                    PersistDisposition.CREATED,
                    preview.preview_id,
                )
        except IntegrityError:
            recovered = await self.result_by_receipt_or_preview(
                telegram_receipt_ref=receipt.telegram_receipt_ref,
                preview_id=pending.preview.preview_id,
            )
            if recovered is not None and recovered.preview_id == pending.preview.preview_id:
                return IssuePreviewResult(
                    PersistDisposition.EXISTING,
                    pending.preview.preview_id,
                )
            return IssuePreviewResult(
                PersistDisposition.OUTCOME_UNKNOWN,
                pending.preview.preview_id,
            )
        except SQLAlchemyError:
            return IssuePreviewResult(
                PersistDisposition.OUTCOME_UNKNOWN,
                pending.preview.preview_id,
            )

    async def load_pending(
        self,
        preview_id: str,
    ) -> DurableManualPreview | None:
        _require_uuid(preview_id, "canonical_preview_id_required")
        try:
            async with self._sessions() as session:
                preview_row = await session.get(ManualPreviewRow, preview_id)
                if preview_row is None:
                    return None
                confirmation = await session.scalar(
                    select(ManualConfirmationRow).where(
                        ManualConfirmationRow.preview_id == preview_id
                    )
                )
                if (
                    confirmation is None
                    or confirmation.state != ConfirmationStatus.PENDING.value
                ):
                    return None
                preview = OrderPreview.from_canonical_bytes(
                    bytes(preview_row.canonical_preview)
                )
                if (
                    preview.preview_id != preview_row.preview_id
                    or preview.preview_hash != preview_row.preview_hash
                ):
                    raise DurableConfirmationError("persisted_preview_corrupt")
                return _pending_from_row(preview_row, preview)
        except SQLAlchemyError:
            raise DurableConfirmationError("preview_read_unavailable") from None

    async def load_preview(
        self,
        preview_id: str,
    ) -> DurableManualPreview | None:
        """Load immutable preview context even after confirmation consumption."""
        _require_uuid(preview_id, "canonical_preview_id_required")
        try:
            async with self._sessions() as session:
                preview_row = await session.get(ManualPreviewRow, preview_id)
                if preview_row is None:
                    return None
                preview = OrderPreview.from_canonical_bytes(
                    bytes(preview_row.canonical_preview)
                )
                if (
                    preview.preview_id != preview_row.preview_id
                    or preview.preview_hash != preview_row.preview_hash
                ):
                    raise DurableConfirmationError("persisted_preview_corrupt")
                return _pending_from_row(preview_row, preview)
        except SQLAlchemyError:
            raise DurableConfirmationError("preview_read_unavailable") from None

    async def confirm_and_persist(
        self,
        command: ConfirmAndPersistCommand,
        *,
        capability: OrderAuthorityCapability,
    ) -> ConfirmAndPersistResult:
        require_order_authority(capability)
        messages, plan = _validated_manual_gate_plan(
            command.intent,
            command.outboxes,
            command.envelope,
        )
        if (
            command.preview_id != command.envelope.preview_id
            or command.intent.intent_id != command.envelope.intent_id
            or command.expected_authority != command.envelope.authority
            or command.intent.authority != command.expected_authority
            or command.receipt.callback_query_ref is None
        ):
            raise DurableConfirmationError("confirm_command_binding_mismatch")
        try:
            async with self._sessions() as session, session.begin():
                preview_row = await session.get(
                    ManualPreviewRow,
                    command.preview_id,
                    with_for_update=True,
                )
                confirmation_row = await session.scalar(
                    select(ManualConfirmationRow)
                    .where(
                        ManualConfirmationRow.preview_id == command.preview_id
                    )
                    .with_for_update()
                )
                if preview_row is None or confirmation_row is None:
                    raise DurableConfirmationError("pending_confirmation_not_found")
                callback_receipt = await _receipt_by_identity(
                    session,
                    command.receipt,
                    lock=True,
                )
                if confirmation_row.state == ConfirmationStatus.CONSUMED.value:
                    if (
                        confirmation_row.intent_id != command.intent.intent_id
                        or confirmation_row.nonce_hash != command.nonce_hash
                    ):
                        raise DurableConfirmationError("confirmation_replay_conflict")
                    if callback_receipt is not None:
                        _require_matching_receipt(
                            callback_receipt,
                            command.receipt,
                        )
                    return ConfirmAndPersistResult(
                        PersistDisposition.EXISTING,
                        command.preview_id,
                        command.intent.intent_id,
                    )
                if confirmation_row.state != ConfirmationStatus.PENDING.value:
                    raise DurableConfirmationError("confirmation_not_pending")
                if callback_receipt is not None:
                    _require_matching_receipt(callback_receipt, command.receipt)
                    raise DurableConfirmationError("callback_receipt_conflict")
                if (
                    preview_row.principal_ref != command.receipt.principal_ref
                    or preview_row.chat_ref != command.receipt.chat_ref
                    or preview_row.execution_attestation_id
                    != command.expected_authority.execution_attestation_id
                    or preview_row.live_epoch != command.expected_authority.live_epoch
                    or preview_row.risk_policy_epoch
                    != command.expected_authority.risk_policy_epoch
                    or preview_row.hashed_account != command.envelope.hashed_account
                    or confirmation_row.nonce_hash != command.nonce_hash
                ):
                    raise DurableConfirmationError(
                        "durable_confirmation_binding_mismatch"
                    )
                preview = OrderPreview.from_canonical_bytes(
                    bytes(preview_row.canonical_preview)
                )
                consumed = validate_confirmation(
                    confirmation=Confirmation(
                        preview_id=confirmation_row.preview_id,
                        nonce_hash=confirmation_row.nonce_hash,
                        preview_hash=preview_row.preview_hash,
                        context_hash=preview.context_hash,
                        telegram_receipt_ref=(
                            confirmation_row.telegram_receipt_ref
                        ),
                        expires_at=confirmation_row.expires_at,
                        status=ConfirmationStatus(confirmation_row.state),
                        confirmed_at=confirmation_row.created_at,
                        consumed_at=confirmation_row.consumed_at,
                    ),
                    preview=preview,
                    current_quote=command.current_quote,
                    current_context=command.current_context,
                    now=command.occurred_at,
                )
                await _save_intent_with_outbox_in_session(
                    session,
                    intent=command.intent,
                    messages=messages,
                    plan=plan,
                    envelope=command.envelope,
                )
                confirmation_row.state = ConfirmationStatus.CONSUMED.value
                confirmation_row.intent_id = command.intent.intent_id
                confirmation_row.telegram_receipt_ref = (
                    command.receipt.telegram_receipt_ref
                )
                confirmation_row.consumed_at = consumed.consumed_at
                confirmation_row.version += 1
                session.add(
                    _receipt_row(
                        command.receipt,
                        processing_state=ReceiptOutcome.INTENT_PERSISTED.value,
                        committed_at=command.occurred_at,
                    )
                )
                parent = await session.scalar(
                    select(AuditEventRow)
                    .where(
                        AuditEventRow.event_type == "preview.issued",
                        AuditEventRow.source_hash == preview.preview_hash,
                    )
                    .order_by(AuditEventRow.sequence.desc())
                    .limit(1)
                )
                confirmation_event = await self._audit.append(
                    session,
                    AuditEventDraft(
                        event_type="confirmation.consumed",
                        entity_ref=_preview_entity(preview.preview_id),
                        redacted_payload_ref=None,
                        source_hash=command.nonce_hash,
                        causal_parent_refs=(
                            () if parent is None else (parent.event_hash,)
                        ),
                        evidence_refs=(
                            preview.preview_hash,
                            command.nonce_hash,
                        ),
                        occurred_at=command.occurred_at,
                    ),
                    recorded_at=command.occurred_at,
                )
                await self._audit.append(
                    session,
                    AuditEventDraft(
                        event_type="intent.persisted",
                        entity_ref=_intent_entity(command.intent.intent_id),
                        redacted_payload_ref=None,
                        source_hash=command.envelope.payload_hash,
                        causal_parent_refs=(confirmation_event.event_hash,),
                        evidence_refs=(
                            preview.preview_hash,
                            command.envelope.payload_hash,
                        ),
                        occurred_at=command.occurred_at,
                    ),
                    recorded_at=command.occurred_at,
                )
                return ConfirmAndPersistResult(
                    PersistDisposition.CREATED,
                    command.preview_id,
                    command.intent.intent_id,
                )
        except IntegrityError:
            recovered = await self.result_by_receipt_or_preview(
                telegram_receipt_ref=command.receipt.telegram_receipt_ref,
                preview_id=command.preview_id,
            )
            if recovered is not None and recovered.intent_id == command.intent.intent_id:
                return ConfirmAndPersistResult(
                    PersistDisposition.EXISTING,
                    command.preview_id,
                    command.intent.intent_id,
                )
            return ConfirmAndPersistResult(
                PersistDisposition.OUTCOME_UNKNOWN,
                command.preview_id,
                command.intent.intent_id,
            )
        except SQLAlchemyError:
            return ConfirmAndPersistResult(
                PersistDisposition.OUTCOME_UNKNOWN,
                command.preview_id,
                command.intent.intent_id,
            )

    async def result_by_receipt_or_preview(
        self,
        *,
        telegram_receipt_ref: str,
        preview_id: str | None = None,
    ) -> ReceiptResult | None:
        _require_hash(
            telegram_receipt_ref,
            "canonical_telegram_reference_required",
        )
        if preview_id is not None:
            _require_uuid(preview_id, "canonical_preview_id_required")
        try:
            async with self._sessions() as session:
                receipt = await session.scalar(
                    select(TelegramUpdateReceiptRow).where(
                        TelegramUpdateReceiptRow.telegram_receipt_ref
                        == telegram_receipt_ref
                    )
                )
                if receipt is not None:
                    return await _receipt_result(session, receipt)
                if preview_id is None:
                    return None
                preview = await session.get(ManualPreviewRow, preview_id)
                if preview is None:
                    return None
                confirmation = await session.scalar(
                    select(ManualConfirmationRow).where(
                        ManualConfirmationRow.preview_id == preview_id
                    )
                )
                return ReceiptResult(
                    (
                        ReceiptOutcome.INTENT_PERSISTED
                        if confirmation is not None
                        and confirmation.state
                        == ConfirmationStatus.CONSUMED.value
                        else ReceiptOutcome.PREVIEW_ISSUED
                    ),
                    preview_id,
                    None if confirmation is None else confirmation.intent_id,
                )
        except SQLAlchemyError:
            raise DurableConfirmationError("receipt_read_unavailable") from None

    async def next_polling_offset(self) -> int:
        try:
            async with self._sessions() as session:
                maximum = await session.scalar(
                    select(func.max(TelegramUpdateReceiptRow.update_id)).where(
                        TelegramUpdateReceiptRow.processing_state != "RECEIVED"
                    )
                )
                return 0 if maximum is None else int(maximum) + 1
        except SQLAlchemyError:
            raise DurableConfirmationError("receipt_read_unavailable") from None


async def _receipt_by_identity(
    session: AsyncSession,
    receipt: TelegramUpdateReceipt,
    *,
    lock: bool = False,
) -> TelegramUpdateReceiptRow | None:
    predicates = [
        TelegramUpdateReceiptRow.update_id == receipt.update_id,
        TelegramUpdateReceiptRow.telegram_receipt_ref
        == receipt.telegram_receipt_ref,
    ]
    if receipt.callback_query_ref is not None:
        predicates.append(
            TelegramUpdateReceiptRow.callback_query_id
            == receipt.callback_query_ref
        )
    statement = select(TelegramUpdateReceiptRow).where(or_(*predicates))
    if lock:
        statement = statement.with_for_update()
    return await session.scalar(statement)


def _receipt_row(
    receipt: TelegramUpdateReceipt,
    *,
    processing_state: str,
    committed_at: datetime,
) -> TelegramUpdateReceiptRow:
    return TelegramUpdateReceiptRow(
        receipt_id=str(
            uuid5(
                NAMESPACE_URL,
                "money-pipe:telegram-receipt:"
                + receipt.telegram_receipt_ref,
            )
        ),
        update_id=receipt.update_id,
        update_kind=receipt.update_kind,
        callback_query_id=receipt.callback_query_ref,
        telegram_receipt_ref=receipt.telegram_receipt_ref,
        principal_ref=receipt.principal_ref,
        chat_ref=receipt.chat_ref,
        processing_state=processing_state,
        received_at=receipt.received_at,
        committed_at=committed_at,
    )


def _require_matching_receipt(
    row: TelegramUpdateReceiptRow,
    receipt: TelegramUpdateReceipt,
) -> None:
    if (
        row.update_id != receipt.update_id
        or row.update_kind != receipt.update_kind
        or row.callback_query_id != receipt.callback_query_ref
        or row.telegram_receipt_ref != receipt.telegram_receipt_ref
        or row.principal_ref != receipt.principal_ref
        or row.chat_ref != receipt.chat_ref
        or row.received_at != receipt.received_at
    ):
        raise DurableConfirmationError("telegram_receipt_identity_conflict")


async def _receipt_result(
    session: AsyncSession,
    receipt: TelegramUpdateReceiptRow,
) -> ReceiptResult:
    if receipt.processing_state == ReceiptOutcome.REJECTED.value:
        return ReceiptResult(ReceiptOutcome.REJECTED, None, None)
    preview = await session.scalar(
        select(ManualPreviewRow).where(
            ManualPreviewRow.telegram_receipt_ref
            == receipt.telegram_receipt_ref
        )
    )
    if preview is not None:
        confirmation = await session.scalar(
            select(ManualConfirmationRow).where(
                ManualConfirmationRow.preview_id == preview.preview_id
            )
        )
        return ReceiptResult(
            (
                ReceiptOutcome.INTENT_PERSISTED
                if confirmation is not None
                and confirmation.state == ConfirmationStatus.CONSUMED.value
                else ReceiptOutcome.PREVIEW_ISSUED
            ),
            preview.preview_id,
            None if confirmation is None else confirmation.intent_id,
        )
    if receipt.callback_query_id is not None:
        confirmation = await session.scalar(
            select(ManualConfirmationRow).where(
                ManualConfirmationRow.telegram_receipt_ref
                == receipt.telegram_receipt_ref
            )
        )
        if confirmation is not None:
            return ReceiptResult(
                (
                    ReceiptOutcome.INTENT_PERSISTED
                    if confirmation.state == ConfirmationStatus.CONSUMED.value
                    else ReceiptOutcome.PREVIEW_ISSUED
                ),
                confirmation.preview_id,
                confirmation.intent_id,
            )
    raise DurableConfirmationError("committed_receipt_result_missing")


def _pending_from_row(
    row: ManualPreviewRow,
    preview: OrderPreview,
) -> DurableManualPreview:
    return DurableManualPreview(
        preview=preview,
        parser_result_hash=row.parser_result_hash,
        authority=AuthorityEpochs(
            row.execution_attestation_id,
            row.live_epoch,
            row.risk_policy_epoch,
        ),
        hashed_account=row.hashed_account,
        principal_ref=row.principal_ref,
        chat_ref=row.chat_ref,
    )


def _validate_preview_confirmation(
    receipt: TelegramUpdateReceipt,
    pending: DurableManualPreview,
    confirmation: Confirmation,
) -> None:
    if not isinstance(pending, DurableManualPreview) or not isinstance(
        confirmation,
        Confirmation,
    ):
        raise DurableConfirmationError("durable_preview_confirmation_required")
    preview = pending.preview
    if (
        confirmation.preview_id != preview.preview_id
        or confirmation.preview_hash != preview.preview_hash
        or confirmation.context_hash != preview.context_hash
        or confirmation.telegram_receipt_ref != receipt.telegram_receipt_ref
        or confirmation.expires_at != preview.expires_at
        or confirmation.status is not ConfirmationStatus.PENDING
        or confirmation.consumed_at is not None
        or pending.principal_ref != receipt.principal_ref
        or pending.chat_ref != receipt.chat_ref
    ):
        raise DurableConfirmationError("durable_preview_confirmation_mismatch")
    _canonical_nonce_hash(confirmation.nonce_hash)


def _canonical_nonce_hash(value: str) -> str:
    if is_canonical_sha256_reference(value):
        return value
    if (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    ):
        return "sha256:" + value
    raise DurableConfirmationError("canonical_nonce_hash_required")


def _error_codes_hash(error_codes: tuple[str, ...]) -> str:
    canonical = "PARSER_ERRORS_V1|" + "|".join(sorted(error_codes))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_error_codes(error_codes: tuple[str, ...]) -> None:
    if (
        not isinstance(error_codes, tuple)
        or not error_codes
        or tuple(sorted(set(error_codes))) != error_codes
        or any(
            not isinstance(code, str) or _ERROR_CODE.fullmatch(code) is None
            for code in error_codes
        )
    ):
        raise DurableConfirmationError("canonical_parser_error_codes_required")


def _receipt_entity(value: str) -> str:
    return "receipt:" + value.removeprefix("sha256:")


def _preview_entity(value: str) -> str:
    return "preview:" + value


def _intent_entity(value: str) -> str:
    return "intent:" + value


def _require_hash(value: object, code: str) -> None:
    if not isinstance(value, str) or not is_canonical_sha256_reference(value):
        raise DurableConfirmationError(code)


def _require_uuid(value: object, code: str) -> None:
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
    except ValueError:
        raise DurableConfirmationError(code) from None


def _require_utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except TypeError, ValueError:
        raise DurableConfirmationError("utc_datetime_required") from None
