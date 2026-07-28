"""RED contract for the complete fake/testnet MANUAL_SIGNAL journey.

The orchestration module intentionally does not exist yet.  These tests define its
smallest useful port: prepare a raw Telegram-like signal, then consume one confirmation
while re-reading authoritative state and atomically persisting intent plus outbox.
Only the existing dispatcher may cross the fake Gate boundary.
"""

from __future__ import annotations

import hashlib
import json
import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from importlib import import_module
from types import ModuleType
from typing import Protocol, cast
from uuid import UUID

import pytest

from money_pipe.control.confirmation import (
    Confirmation,
    ConfirmationBook,
    ConfirmationStatus,
    HmacConfirmationNonceIssuer,
    IssuedConfirmation,
    validate_confirmation,
)
from money_pipe.control.telegram.authority import (
    ManualIngressAuthorityError,
    ManualIngressCapability,
    create_manual_ingress_pair,
)
from money_pipe.control.telegram.manual_router import (
    ManualTelegramRouter,
    ManualTelegramRouterError,
)
from money_pipe.domain.enums import MarketType, OrderSide
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.exchange.gate.client import GateRestClient
from money_pipe.exchange.gate.models import GateHttpRequest, GateHttpResponse, GateTransport
from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    require_order_authority,
)
from money_pipe.execution.dispatcher import DispatchOutcome
from money_pipe.execution.gate_result import GateOrderResult
from money_pipe.execution.gate_sender import ManualGateSender
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    InMemoryOutboxRepository,
    OutboxClaim,
    OutboxMessage,
    OutboxState,
    RepositoryUnavailableError,
    SendReceipt,
)
from money_pipe.execution.pre_send import (
    ManualPreSendEnvelope,
    ManualPreSendGuard,
    PreSendReason,
)
from money_pipe.persistence.repository import (
    OrderIntentRecord,
    PersistenceContractError,
    validate_intent_outbox_pair,
)
from money_pipe.persistence.confirmation import (
    ConfirmAndPersistCommand,
    ConfirmAndPersistResult,
    DurableManualPreview,
    IssuePreviewResult,
    PersistDisposition,
    ReceiptOutcome,
    ReceiptResult,
    TelegramUpdateReceipt,
)
from money_pipe.risk.policy import ManualRiskPolicy, RiskDecision, RiskRequest, RiskSnapshot
from money_pipe.risk.preview import (
    FuturesPreviewInputs,
    OrderPreview,
    Quote,
    TradingEnvironment,
    TradingMode,
)
from money_pipe.risk.reservation import ExposureReservation, ReservationBook
from money_pipe.signals.models import ParsedSignal, SignalStatus

pytestmark = pytest.mark.integration

D = Decimal
NOW = datetime(2026, 7, 17, 3, 0, tzinfo=UTC)
BUDGET = D("400")


def _sha(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


AUTHORITY = AuthorityEpochs(_sha("synthetic-execution-attestation"), 7, 11)
HASHED_ACCOUNT = _sha("synthetic-testnet-account")
TELEGRAM_RECEIPT = _sha("synthetic-telegram-receipt")
NONCE = _sha("synthetic-one-time-confirmation")
MASKED_ACCOUNT = "bot-***-7f2a"
AUTHORIZED_PRINCIPAL_REF = _sha("synthetic-authorized-telegram-principal")
AUTHORIZED_CHAT_REF = _sha("synthetic-authorized-private-chat")

RAW_SIGNAL = """\
/KRW
symbol: MUST_IGNORE_KRW
direction: SHORT
market: PERPETUAL
leverage: 99
entry: 999999
target: 1
stop: 777777
condition: quoted only
/USDT
symbol: SYN_USDT
direction: LONG
market: SPOT
entry: 100 @ 50%
entry: 95 @ 50%
target: 110
stop: 90
condition: quoted or current
"""

RAW_FUTURES_SIGNAL = """\
/USDT
symbol: SYN_USDT
direction: LONG
market: PERPETUAL
leverage: 2
entry: 100 @ 50%
entry: 95 @ 50%
target: 110
stop: 80
condition: quoted or current
"""


@dataclass(frozen=True, slots=True)
class ManualAccountSnapshot:
    """Authoritative account/risk inputs read at preview and confirmation time."""

    environment: TradingEnvironment
    hashed_account: str
    masked_account: str
    live_locked: bool
    authority: AuthorityEpochs
    equity: Decimal
    risk_policy_version: str
    risk_policy_hash: str
    account_state_hash: str
    risk_state_hash: str
    risk_snapshot: RiskSnapshot


@dataclass(frozen=True, slots=True)
class ManualMarketSnapshot:
    """Fresh selected-market metadata and quote required by preview creation."""

    symbol: str
    base_asset: str
    market: MarketType
    metadata_hash: str
    quantity_quantum: Decimal
    price_tick: Decimal
    leverage: Decimal
    fee_rate: Decimal
    slippage_rate: Decimal
    quote: Quote


@dataclass(frozen=True, slots=True)
class ManualFuturesMarketSnapshot(ManualMarketSnapshot):
    futures: FuturesPreviewInputs
    futures_execution_terms: FuturesExecutionTerms


class AccountReader(Protocol):
    async def load(self, *, symbol: str, market: MarketType) -> ManualAccountSnapshot: ...


class MarketReader(Protocol):
    async def select(
        self,
        *,
        symbol: str,
        market: MarketType,
        selected_leverage: Decimal | None,
    ) -> ManualMarketSnapshot: ...


class IntentOutboxWriter(Protocol):
    async def save_intent_with_outbox(
        self,
        intent: OrderIntentRecord,
        messages: OutboxMessage | tuple[OutboxMessage, ...],
        envelope: ManualPreSendEnvelope,
        *,
        capability: OrderAuthorityCapability,
    ) -> None: ...


class IdFactory(Protocol):
    def new(self, purpose: str) -> str: ...


class PreparedManualSignal(Protocol):
    @property
    def signal(self) -> ParsedSignal: ...

    @property
    def preview(self) -> OrderPreview: ...

    @property
    def confirmation(self) -> IssuedConfirmation: ...

    @property
    def risk_decision(self) -> RiskDecision: ...


class ConfirmedManualSignal(Protocol):
    @property
    def intent(self) -> OrderIntentRecord: ...

    @property
    def outboxes(self) -> tuple[OutboxMessage, ...]: ...

    @property
    def outbox(self) -> OutboxMessage: ...

    @property
    def reservation(self) -> ExposureReservation: ...


class ManualSignalServiceContract(Protocol):
    async def prepare(
        self,
        *,
        raw_text: str,
        budget: Decimal,
        telegram_receipt_ref: str,
        ingress: ManualIngressCapability,
    ) -> PreparedManualSignal: ...

    async def confirm(
        self,
        *,
        preview_id: str,
        nonce: str,
        ingress: ManualIngressCapability,
    ) -> ConfirmedManualSignal: ...

    async def submit_confirmed(self, command: object, confirmation: object) -> str: ...

    async def dispatch_once(self) -> object: ...


@dataclass(frozen=True, slots=True)
class ClosedCommandEvidence:
    command_id: str
    intent_id: str
    parser_result_hash: str
    preview_hash: str
    confirmation_ref: str


@dataclass(frozen=True, slots=True)
class ConsumedConfirmationEvidence:
    confirmation_ref: str


@dataclass(frozen=True, slots=True)
class TelegramPrincipalEnvelope:
    principal_ref: str | None
    chat_ref: str | None
    chat_type: str


AUTHORIZED_PRINCIPAL = TelegramPrincipalEnvelope(
    principal_ref=AUTHORIZED_PRINCIPAL_REF,
    chat_ref=AUTHORIZED_CHAT_REF,
    chat_type="private",
)


class MutableClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


class SyntheticIds:
    """Purpose-labelled deterministic UUIDs; none originate outside this test."""

    def __init__(self) -> None:
        self.counter = 0

    def new(self, purpose: str) -> str:
        assert purpose in {
            "preview",
            "intent",
            "correlation",
            "outbox",
            "payload",
            "reservation",
        }
        self.counter += 1
        return str(UUID(int=self.counter))


class FakeAccountReader:
    def __init__(self, value: ManualAccountSnapshot) -> None:
        self.value = value
        self.calls: list[tuple[str, MarketType]] = []

    async def load(self, *, symbol: str, market: MarketType) -> ManualAccountSnapshot:
        self.calls.append((symbol, market))
        return self.value


class FakeMarketReader:
    def __init__(self, value: ManualMarketSnapshot) -> None:
        self.value = value
        self.calls: list[tuple[str, MarketType, Decimal | None]] = []

    async def select(
        self,
        *,
        symbol: str,
        market: MarketType,
        selected_leverage: Decimal | None = None,
    ) -> ManualMarketSnapshot:
        self.calls.append((symbol, market, selected_leverage))
        assert (symbol, market) == (self.value.symbol, self.value.market)
        return self.value


class FakeAtomicStore:
    """One fake transaction port plus the repository polled by the dispatcher."""

    def __init__(
        self,
        *,
        fail_commit: bool = False,
        lose_commit_ack: bool = False,
    ) -> None:
        self.fail_commit = fail_commit
        self.lose_commit_ack = lose_commit_ack
        self.intents: list[OrderIntentRecord] = []
        self.envelopes: dict[str, ManualPreSendEnvelope] = {}
        self.reservation_states: dict[str, str] = {}
        self.reservation_by_outbox: dict[str, str] = {}
        self.reservation_owners: dict[str, tuple[str, MarketType]] = {}
        self.order_states: dict[str, OutboxState] = {}
        self.audit_events: list[tuple[str, OutboxState]] = []
        self.gate_results: dict[str, GateOrderResult] = {}
        self.outbox = InMemoryOutboxRepository()
        self.receipts_by_ref: dict[str, TelegramUpdateReceipt] = {}
        self.receipts_by_update: dict[int, str] = {}
        self.receipt_results: dict[str, ReceiptResult] = {}
        self.previews: dict[str, DurableManualPreview] = {}
        self.confirmations: dict[str, Confirmation] = {}
        self.manual_audit_events: list[str] = []
        self._manual_lock = asyncio.Lock()

    async def reject_receipt(
        self,
        receipt: TelegramUpdateReceipt,
        *,
        source_hash: str,
        parser_result_hash: str,
        error_codes: tuple[str, ...],
        recorded_at: datetime,
    ) -> ReceiptResult:
        del source_hash, parser_result_hash, error_codes, recorded_at
        async with self._manual_lock:
            existing = self._existing_receipt(receipt)
            if existing is not None:
                return existing
            result = ReceiptResult(ReceiptOutcome.REJECTED, None, None)
            self._record_receipt(receipt, result)
            self.manual_audit_events.append("telegram.receipt.rejected")
            return result

    async def issue_preview(
        self,
        receipt: TelegramUpdateReceipt,
        pending: DurableManualPreview,
        confirmation: Confirmation,
        *,
        source_hash: str,
        recorded_at: datetime,
    ) -> IssuePreviewResult:
        del source_hash, recorded_at
        async with self._manual_lock:
            existing = self._existing_receipt(receipt)
            if existing is not None:
                if existing.preview_id != pending.preview.preview_id:
                    raise PersistenceContractError("receipt_preview_conflict")
                return IssuePreviewResult(
                    PersistDisposition.EXISTING,
                    pending.preview.preview_id,
                )
            self.previews[pending.preview.preview_id] = pending
            self.confirmations[pending.preview.preview_id] = confirmation
            self._record_receipt(
                receipt,
                ReceiptResult(
                    ReceiptOutcome.PREVIEW_ISSUED,
                    pending.preview.preview_id,
                    None,
                ),
            )
            self.manual_audit_events.extend(
                (
                    "telegram.receipt.accepted",
                    "parser.result.accepted",
                    "preview.issued",
                )
            )
            return IssuePreviewResult(
                PersistDisposition.CREATED,
                pending.preview.preview_id,
            )

    async def load_pending(
        self,
        preview_id: str,
    ) -> DurableManualPreview | None:
        confirmation = self.confirmations.get(preview_id)
        if (
            confirmation is None
            or confirmation.status is not ConfirmationStatus.PENDING
        ):
            return None
        return self.previews.get(preview_id)

    async def load_preview(
        self,
        preview_id: str,
    ) -> DurableManualPreview | None:
        return self.previews.get(preview_id)

    async def confirm_and_persist(
        self,
        command: ConfirmAndPersistCommand,
        *,
        capability: OrderAuthorityCapability,
    ) -> ConfirmAndPersistResult:
        require_order_authority(capability)
        async with self._manual_lock:
            confirmation = self.confirmations.get(command.preview_id)
            pending = self.previews.get(command.preview_id)
            if confirmation is None or pending is None:
                raise PersistenceContractError("pending_confirmation_not_found")
            if confirmation.status is ConfirmationStatus.CONSUMED:
                existing = self.receipt_results.get(
                    command.receipt.telegram_receipt_ref
                )
                if (
                    confirmation.consumed_at is None
                    or existing is not None
                    and existing.intent_id != command.intent.intent_id
                ):
                    raise PersistenceContractError("confirmation_replay_conflict")
                return ConfirmAndPersistResult(
                    PersistDisposition.EXISTING,
                    command.preview_id,
                    command.intent.intent_id,
                )
            consumed = validate_confirmation(
                confirmation=confirmation,
                preview=pending.preview,
                current_quote=command.current_quote,
                current_context=command.current_context,
                now=command.occurred_at,
            )
            try:
                await self.save_intent_with_outbox(
                    command.intent,
                    command.outboxes,
                    command.envelope,
                    capability=capability,
                )
            except RepositoryUnavailableError:
                committed = any(
                    row.intent_id == command.intent.intent_id
                    for row in self.intents
                )
                if committed:
                    self.confirmations[command.preview_id] = consumed
                    self._record_receipt(
                        command.receipt,
                        ReceiptResult(
                            ReceiptOutcome.INTENT_PERSISTED,
                            command.preview_id,
                            command.intent.intent_id,
                        ),
                    )
                return ConfirmAndPersistResult(
                    PersistDisposition.OUTCOME_UNKNOWN,
                    command.preview_id,
                    command.intent.intent_id,
                )
            self.confirmations[command.preview_id] = consumed
            self._record_receipt(
                command.receipt,
                ReceiptResult(
                    ReceiptOutcome.INTENT_PERSISTED,
                    command.preview_id,
                    command.intent.intent_id,
                ),
            )
            self.manual_audit_events.extend(
                ("confirmation.consumed", "intent.persisted")
            )
            return ConfirmAndPersistResult(
                PersistDisposition.CREATED,
                command.preview_id,
                command.intent.intent_id,
            )

    async def result_by_receipt_or_preview(
        self,
        *,
        telegram_receipt_ref: str,
        preview_id: str | None = None,
    ) -> ReceiptResult | None:
        result = self.receipt_results.get(telegram_receipt_ref)
        if result is not None:
            return result
        if preview_id is None:
            return None
        confirmation = self.confirmations.get(preview_id)
        if confirmation is None:
            return None
        return ReceiptResult(
            (
                ReceiptOutcome.INTENT_PERSISTED
                if confirmation.status is ConfirmationStatus.CONSUMED
                else ReceiptOutcome.PREVIEW_ISSUED
            ),
            preview_id,
            next(
                (
                    row.intent_id
                    for row in self.intents
                    if row.intent_id
                    == self._stable_intent_id_for_preview(preview_id)
                ),
                None,
            ),
        )

    async def next_polling_offset(self) -> int:
        return (
            0
            if not self.receipts_by_update
            else max(self.receipts_by_update) + 1
        )

    def _existing_receipt(
        self,
        receipt: TelegramUpdateReceipt,
    ) -> ReceiptResult | None:
        existing_ref = self.receipts_by_update.get(receipt.update_id)
        if existing_ref is not None and existing_ref != receipt.telegram_receipt_ref:
            raise PersistenceContractError("telegram_receipt_identity_conflict")
        existing = self.receipts_by_ref.get(receipt.telegram_receipt_ref)
        if existing is not None and existing != receipt:
            raise PersistenceContractError("telegram_receipt_identity_conflict")
        return self.receipt_results.get(receipt.telegram_receipt_ref)

    def _record_receipt(
        self,
        receipt: TelegramUpdateReceipt,
        result: ReceiptResult,
    ) -> None:
        self.receipts_by_ref[receipt.telegram_receipt_ref] = receipt
        self.receipts_by_update[receipt.update_id] = (
            receipt.telegram_receipt_ref
        )
        self.receipt_results[receipt.telegram_receipt_ref] = result

    @staticmethod
    def _stable_intent_id_for_preview(preview_id: str) -> str:
        from uuid import NAMESPACE_URL, uuid5

        return str(
            uuid5(
                NAMESPACE_URL,
                f"money-pipe:manual-command:{preview_id}:intent",
            )
        )

    async def save_intent_with_outbox(
        self,
        intent: OrderIntentRecord,
        messages: tuple[OutboxMessage, ...],
        envelope: ManualPreSendEnvelope,
        *,
        capability: OrderAuthorityCapability,
    ) -> None:
        require_order_authority(capability)
        if isinstance(messages, OutboxMessage):
            messages = (messages,)
        if not isinstance(messages, tuple) or not messages:
            raise PersistenceContractError("manual_outbox_tuple_required")
        for message in messages:
            validate_intent_outbox_pair(intent, message)
        envelope.verify()
        assert all(
            (envelope.intent_id, envelope.payload_ref, envelope.authority)
            == (intent.intent_id, message.payload_ref, intent.authority)
            for message in messages
        )
        if self.fail_commit:
            raise RepositoryUnavailableError("repository_unavailable")
        owner = (envelope.hashed_account, envelope.market)
        if any(
            self.reservation_states.get(reservation_id) in {"ACTIVE", "SUBMITTED"}
            and self.reservation_owners.get(reservation_id) == owner
            for reservation_id in self.reservation_states
        ):
            raise PersistenceContractError("active_owner_conflict")
        staged_outbox = InMemoryOutboxRepository(messages)
        self.intents.append(intent)
        self.envelopes[envelope.payload_ref] = envelope
        self.reservation_states[envelope.reservation_id] = "ACTIVE"
        self.reservation_owners[envelope.reservation_id] = owner
        for message in messages:
            self.reservation_by_outbox[message.outbox_id] = envelope.reservation_id
            self._record_order_state(message, OutboxState.PENDING)
        self.outbox = staged_outbox
        if self.lose_commit_ack:
            raise RepositoryUnavailableError("repository_unavailable")

    async def get(self, payload_ref: str) -> ManualPreSendEnvelope | None:
        return self.envelopes.get(payload_ref)

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        return await self.outbox.claim_next(owner, now=now, lease=lease)

    async def prepare_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        current_authority: AuthorityEpochs,
        now: datetime,
        fixed_request_expiry: datetime,
    ) -> OutboxMessage | None:
        prepared = await self.outbox.prepare_unknown_in_flight(
            claim,
            current_authority=current_authority,
            now=now,
            fixed_request_expiry=fixed_request_expiry,
        )
        if prepared is None:
            self._set_reservation_state(claim.outbox_id, "RELEASED")
            poisoned = await self.outbox.get(claim.outbox_id)
            self._record_order_state(poisoned, OutboxState.POISON)
        else:
            self._record_order_state(prepared, OutboxState.UNKNOWN_IN_FLIGHT)
        return prepared

    async def acknowledge(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None:
        message = await self.outbox.get(claim.outbox_id)
        gate_result = getattr(result, "gate_order_result", None)
        if (
            not isinstance(gate_result, GateOrderResult)
            or gate_result.exchange_order_id != message.exchange_order_id
        ):
            raise PersistenceContractError("canonical_gate_order_result_required")
        await self.outbox.acknowledge(claim, result, now=now)
        self._set_reservation_state(claim.outbox_id, "SUBMITTED")
        self._record_order_state(message, OutboxState.ACKED)
        self.gate_results[gate_result.exchange_order_id] = gate_result
        self.manual_audit_events.append("gate.result.reconciled")

    async def poison_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        message = await self.outbox.get(claim.outbox_id)
        await self.outbox.poison_unknown_in_flight(claim, reason=reason, now=now)
        self._set_reservation_state(claim.outbox_id, "RELEASED")
        self._record_order_state(message, OutboxState.POISON)

    async def get_outbox(self, outbox_id: str) -> OutboxMessage:
        return await self.outbox.get(outbox_id)

    def _set_reservation_state(self, outbox_id: str, state: str) -> None:
        reservation_id = self.reservation_by_outbox.get(outbox_id)
        if reservation_id is not None:
            self.reservation_states[reservation_id] = state

    def _record_order_state(self, message: OutboxMessage, state: OutboxState) -> None:
        if message.exchange_order_id is None:
            return
        self.order_states[message.exchange_order_id] = state
        self.audit_events.append((message.exchange_order_id, state))


class FakeDurableOutboxRepository:
    """Outbox view that atomically mirrors durable reservation state transitions."""

    def __init__(self, store: FakeAtomicStore) -> None:
        self.store = store

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        return await self.store.claim_next(owner, now=now, lease=lease)

    async def claim_unknown_in_flight(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        return await self.store.outbox.claim_unknown_in_flight(owner, now=now, lease=lease)

    async def prepare_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        current_authority: AuthorityEpochs,
        now: datetime,
        fixed_request_expiry: datetime,
    ) -> OutboxMessage | None:
        return await self.store.prepare_unknown_in_flight(
            claim,
            current_authority=current_authority,
            now=now,
            fixed_request_expiry=fixed_request_expiry,
        )

    async def verify_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
    ) -> bool:
        return await self.store.outbox.verify_send_fence(
            claim,
            expected_authority=expected_authority,
            now=now,
        )

    def hold_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
        capability: OrderAuthorityCapability,
    ) -> object:
        return self.store.outbox.hold_send_fence(
            claim,
            expected_authority=expected_authority,
            now=now,
            capability=capability,
        )

    async def record_submission_unknown(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        occurred_at: datetime,
        capability: OrderAuthorityCapability,
    ) -> None:
        await self.store.outbox.record_submission_unknown(
            claim,
            reason=reason,
            occurred_at=occurred_at,
            capability=capability,
        )

    async def acknowledge(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None:
        await self.store.acknowledge(claim, result, now=now)

    async def reject_definitively(
        self,
        claim: OutboxClaim,
        result: SendReceipt,
        *,
        now: datetime,
    ) -> None:
        await self.store.outbox.reject_definitively(claim, result, now=now)
        self.store._set_reservation_state(claim.outbox_id, "RELEASED")
        message = await self.store.outbox.get(claim.outbox_id)
        self.store._record_order_state(message, OutboxState.POISON)

    async def poison_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        await self.store.poison_unknown_in_flight(claim, reason=reason, now=now)

    async def get(self, outbox_id: str) -> OutboxMessage:
        return await self.store.outbox.get(outbox_id)


class CurrentEpochs:
    def __init__(self, account_reader: FakeAccountReader) -> None:
        self.account_reader = account_reader

    async def current(self) -> AuthorityEpochs:
        return self.account_reader.value.authority


class ActiveReservationValidator:
    def __init__(self, store: FakeAtomicStore) -> None:
        self.store = store

    async def validate(
        self,
        *,
        reservation_id: str,
        preview_id: str,
        request: RiskRequest,
        snapshot: RiskSnapshot,
    ) -> bool:
        try:
            UUID(reservation_id)
        except ValueError:
            return False
        envelope = next(
            (
                item
                for item in self.store.envelopes.values()
                if item.preview_id == preview_id and item.reservation_id == reservation_id
            ),
            None,
        )
        return (
            envelope is not None
            and self.store.reservation_states.get(reservation_id) in {"ACTIVE", "SUBMITTED"}
            and envelope.risk_request == request
            and ManualRiskPolicy().evaluate(envelope.risk_request, snapshot).allowed
        )


class FakeReconcilingGate(GateTransport):
    """Exercise real Gate signing while deterministically recovering lost spot writes."""

    def __init__(self, *, reconciliation_matches: int = 1) -> None:
        self.reconciliation_matches = reconciliation_matches
        self.submit_calls = 0
        self.unknown_results = 0
        self.reconcile_calls = 0
        self.sent: list[str] = []
        self.requests: list[GateHttpRequest] = []
        self._spot_order: dict[str, object] | None = None

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        self.requests.append(request)
        if request.method == "POST" and request.path == "/spot/orders":
            self.submit_calls += 1
            body = json.loads(request.body)
            assert isinstance(body, dict)
            self.sent.append(str(body["text"]))
            self._spot_order = body
            self.unknown_results += 1
            raise TimeoutError("synthetic_lost_spot_response")
        if request.method == "POST" and request.path == "/futures/usdt/orders":
            self.submit_calls += 1
            body = json.loads(request.body)
            assert isinstance(body, dict)
            self.sent.append(str(body["text"]))
            return GateHttpResponse(
                status_code=201,
                payload={"id_string": str(9_000 + self.submit_calls)},
            )
        if request.method == "GET" and request.path.startswith("/spot/orders/"):
            self.reconcile_calls += 1
            return GateHttpResponse(
                status_code=200,
                payload=self._spot_candidates(),
            )
        if request.method == "GET" and request.path == "/spot/orders":
            if "status=open" in request.query:
                self.reconcile_calls += 1
                return GateHttpResponse(status_code=200, payload=self._spot_candidates())
            return GateHttpResponse(status_code=200, payload=[])
        if request.method == "GET" and request.path == "/spot/my_trades":
            return GateHttpResponse(status_code=200, payload=[])
        raise AssertionError((request.method, request.path, request.query))

    def _spot_candidates(self) -> list[dict[str, object]]:
        assert self._spot_order is not None
        body = self._spot_order
        return [
            {
                "id": str(8_000 + index),
                "text": body["text"],
                "create_time": NOW.timestamp(),
                "currency_pair": body["currency_pair"],
                "type": "limit",
                "account": "spot",
                "side": body["side"],
                "amount": body["amount"],
                "price": body["price"],
                "time_in_force": "gtc",
                "status": "open",
                "left": body["amount"],
                "filled_total": "0",
                "rebated_fee": "0",
                "rebated_fee_currency": "USDT",
            }
            for index in range(self.reconciliation_matches)
        ]


@dataclass(slots=True)
class JourneyHarness:
    clock: MutableClock
    account_reader: FakeAccountReader
    market_reader: FakeMarketReader
    store: FakeAtomicStore
    reservations: ReservationBook
    gate: FakeReconcilingGate
    service: ManualSignalServiceContract
    router: ManualTelegramRouter


def _manual_service_module() -> ModuleType:
    return import_module("money_pipe.execution.manual_service")


def _reporting_modules() -> tuple[ModuleType, ModuleType]:
    return (
        import_module("money_pipe.reporting.preview"),
        import_module("money_pipe.reporting.trade"),
    )


def _account_snapshot() -> ManualAccountSnapshot:
    return ManualAccountSnapshot(
        environment=TradingEnvironment.TESTNET,
        hashed_account=HASHED_ACCOUNT,
        masked_account=MASKED_ACCOUNT,
        live_locked=True,
        authority=AUTHORITY,
        equity=D("10000"),
        risk_policy_version="MANUAL_V1",
        risk_policy_hash=_sha("synthetic-manual-v1-policy"),
        account_state_hash=_sha("synthetic-account-state-v1"),
        risk_state_hash=_sha("synthetic-risk-state-v1"),
        risk_snapshot=RiskSnapshot(
            aggregate_open_risk=D("0"),
            spot_budget=D("0"),
            futures_margin=D("0"),
            futures_notional=D("0"),
            manual_intents=0,
            external_or_orphaned=False,
            daily_loss=D("0"),
            drawdown=D("0"),
        ),
    )


def _market_snapshot() -> ManualMarketSnapshot:
    return ManualMarketSnapshot(
        symbol="SYN_USDT",
        base_asset="SYN",
        market=MarketType.SPOT,
        metadata_hash=_sha("synthetic-spot-metadata-v1"),
        quantity_quantum=D("0.001"),
        price_tick=D("0.01"),
        leverage=D("1"),
        fee_rate=D("0.001"),
        slippage_rate=D("0.001"),
        quote=Quote(best_ask=D("99.50"), best_bid=D("99.40"), captured_at=NOW),
    )


def _futures_market_snapshot() -> ManualFuturesMarketSnapshot:
    return ManualFuturesMarketSnapshot(
        symbol="SYN_USDT",
        base_asset="SYN",
        market=MarketType.PERPETUAL,
        metadata_hash=_sha("synthetic-perpetual-metadata-v1"),
        quantity_quantum=D("0.001"),
        price_tick=D("0.01"),
        leverage=D("2"),
        fee_rate=D("0.001"),
        slippage_rate=D("0.001"),
        quote=Quote(best_ask=D("99.50"), best_bid=D("99.40"), captured_at=NOW),
        futures=FuturesPreviewInputs(
            maintenance_margin_rate=D("0.01"),
            liquidation_price=D("60"),
            mark_price=D("100"),
            gap_stress_ratio=D("0.05"),
            liquidation_buffer=D("0.10"),
            funding_rate=D("0.001"),
            trigger_basis="MARK_PRICE",
        ),
        futures_execution_terms=FuturesExecutionTerms(
            symbol="SYN_USDT",
            metadata_hash=_sha("synthetic-perpetual-metadata-v1"),
            quanto_multiplier=D("1"),
            contract_quantum=D("0.001"),
            contract_min=D("0.001"),
            contract_max=D("1000000"),
            price_tick=D("0.01"),
        ),
    )


def _harness(
    *,
    fail_commit: bool = False,
    lose_commit_ack: bool = False,
    rotate_nonce: bool = False,
    market_snapshot: ManualMarketSnapshot | None = None,
    reconciliation_matches: int = 1,
) -> JourneyHarness:
    module = _manual_service_module()
    service_type = module.ManualSignalService
    clock = MutableClock()
    account_reader = FakeAccountReader(_account_snapshot())
    market_reader = FakeMarketReader(market_snapshot or _market_snapshot())
    store = FakeAtomicStore(
        fail_commit=fail_commit,
        lose_commit_ack=lose_commit_ack,
    )
    policy = ManualRiskPolicy()
    reservations = ReservationBook(policy)
    gate = FakeReconcilingGate(reconciliation_matches=reconciliation_matches)
    gate_client = GateRestClient(
        api_key="synthetic-test-key",
        api_secret=b"synthetic-test-secret",
        transport=gate,
        clock=clock,
    )
    gate_sender = ManualGateSender(payload_store=store, client=gate_client)
    dispatcher_repository = FakeDurableOutboxRepository(store)
    ingress_pair = create_manual_ingress_pair(
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        chat_ref=AUTHORIZED_CHAT_REF,
    )
    nonce_values = iter((NONCE, _sha("synthetic-second-confirmation")))
    nonce_factory = (lambda: next(nonce_values)) if rotate_nonce else (lambda: NONCE)
    service = cast(
        ManualSignalServiceContract,
        service_type(
            account_reader=cast(AccountReader, account_reader),
            market_reader=cast(MarketReader, market_reader),
            risk_policy=policy,
            confirmation_book=ConfirmationBook(nonce_factory=nonce_factory),
            reservation_book=reservations,
            unit_of_work=cast(IntentOutboxWriter, store),
            manual_command_uow=store,
            nonce_issuer=HmacConfirmationNonceIssuer(
                b"synthetic-restart-stable-nonce-secret"
            ),
            ingress_verifier=ingress_pair.verifier,
            dispatcher_repository=dispatcher_repository,
            authority_provider=CurrentEpochs(account_reader),
            pre_send_guard=ManualPreSendGuard(
                payload_store=store,
                account_reader=account_reader,
                market_reader=market_reader,
                risk_policy=policy,
                reservation_validator=ActiveReservationValidator(store),
                clock=clock,
            ),
            external_sender=gate_sender,
            dispatcher_owner_id="dispatcher-testnet",
            id_factory=cast(IdFactory, SyntheticIds()),
            clock=clock,
        ),
    )
    router = ManualTelegramRouter(
        authorized_principal=AUTHORIZED_PRINCIPAL,
        manual_service=service,
        ingress_issuer=ingress_pair.issuer,
        clock=clock,
    )
    return JourneyHarness(
        clock=clock,
        account_reader=account_reader,
        market_reader=market_reader,
        store=store,
        reservations=reservations,
        gate=gate,
        service=service,
        router=router,
    )


def _restart_harness(harness: JourneyHarness) -> JourneyHarness:
    """Recompose process-local services around the same durable test state."""
    module = _manual_service_module()
    policy = ManualRiskPolicy()
    reservations = ReservationBook(policy)
    ingress_pair = create_manual_ingress_pair(
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        chat_ref=AUTHORIZED_CHAT_REF,
    )
    gate_client = GateRestClient(
        api_key="synthetic-test-key",
        api_secret=b"synthetic-test-secret",
        transport=harness.gate,
        clock=harness.clock,
    )
    service = cast(
        ManualSignalServiceContract,
        module.ManualSignalService(
            account_reader=cast(AccountReader, harness.account_reader),
            market_reader=cast(MarketReader, harness.market_reader),
            risk_policy=policy,
            reservation_book=reservations,
            manual_command_uow=harness.store,
            nonce_issuer=HmacConfirmationNonceIssuer(
                b"synthetic-restart-stable-nonce-secret"
            ),
            ingress_verifier=ingress_pair.verifier,
            dispatcher_repository=FakeDurableOutboxRepository(harness.store),
            authority_provider=CurrentEpochs(harness.account_reader),
            pre_send_guard=ManualPreSendGuard(
                payload_store=harness.store,
                account_reader=harness.account_reader,
                market_reader=harness.market_reader,
                risk_policy=policy,
                reservation_validator=ActiveReservationValidator(harness.store),
                clock=harness.clock,
            ),
            external_sender=ManualGateSender(
                payload_store=harness.store,
                client=gate_client,
            ),
            dispatcher_owner_id="dispatcher-testnet-restarted",
            id_factory=cast(IdFactory, SyntheticIds()),
            clock=harness.clock,
        ),
    )
    router = ManualTelegramRouter(
        authorized_principal=AUTHORIZED_PRINCIPAL,
        manual_service=service,
        ingress_issuer=ingress_pair.issuer,
        clock=harness.clock,
    )
    return JourneyHarness(
        clock=harness.clock,
        account_reader=harness.account_reader,
        market_reader=harness.market_reader,
        store=harness.store,
        reservations=reservations,
        gate=harness.gate,
        service=service,
        router=router,
    )


async def _prepare(harness: JourneyHarness) -> PreparedManualSignal:
    return cast(
        PreparedManualSignal,
        await harness.router.prepare(
            principal=AUTHORIZED_PRINCIPAL,
            raw_text=RAW_SIGNAL,
            budget=BUDGET,
            telegram_receipt_ref=TELEGRAM_RECEIPT,
        ),
    )


async def _confirm(
    harness: JourneyHarness,
    *,
    preview_id: str,
    nonce: str,
) -> ConfirmedManualSignal:
    return cast(
        ConfirmedManualSignal,
        await harness.router.confirm(
            principal=AUTHORIZED_PRINCIPAL,
            preview_id=preview_id,
            nonce=nonce,
        ),
    )


def _manual_error_type() -> type[Exception]:
    return cast(type[Exception], _manual_service_module().ManualSignalError)


def _pre_send_guard(harness: JourneyHarness) -> ManualPreSendGuard:
    return ManualPreSendGuard(
        payload_store=harness.store,
        account_reader=harness.account_reader,
        market_reader=harness.market_reader,
        risk_policy=ManualRiskPolicy(),
        reservation_validator=ActiveReservationValidator(harness.store),
        clock=harness.clock,
    )


def _error_code(error: BaseException) -> str | None:
    return cast(str | None, getattr(error, "code", None))


def _render_trade_report(
    prepared: PreparedManualSignal,
    confirmed: ConfirmedManualSignal,
    delivered: OutboxMessage,
    store: FakeAtomicStore,
) -> str:
    preview_module, trade_module = _reporting_modules()
    risk_limit_type = preview_module.RiskLimitStatus
    context_type = preview_module.ReportContext
    report_from_result = trade_module.trade_report_from_gate_result
    render = trade_module.render_trade_report
    preview = prepared.preview
    remaining = dict(preview.limit_remaining)
    context = context_type(
        environment=preview.environment,
        mode=preview.mode,
        market=preview.market,
        masked_account=preview.masked_subaccount,
        live_locked=preview.live_locked,
        live_epoch=preview.live_epoch,
        risk_policy_epoch=confirmed.outbox.risk_policy_epoch,
        risk_policy_version=preview.risk_policy_version,
        risk_limits=tuple(
            risk_limit_type(name=name, utilization=value, remaining=remaining[name])
            for name, value in preview.limit_utilization
        ),
    )
    if delivered.exchange_order_id is None:
        raise AssertionError("persisted_exchange_order_id_required")
    report = report_from_result(
        context=context,
        symbol=preview.symbol,
        side=OrderSide.BUY,
        result=store.gate_results[delivered.exchange_order_id],
        reference_price=preview.effective_entries[delivered.submission_sequence],
        planned_loss=preview.planned_loss,
        gap_stressed_loss=preview.gap_stressed_loss,
        funding=D("0"),
        realized_pnl=D("0"),
        unrealized_pnl=D("0"),
        latency_ms=100,
    )
    return cast(str, render(report))


def test_manual_service_exposes_the_minimal_prepare_confirm_api() -> None:
    module = _manual_service_module()

    assert callable(module.ManualSignalService)
    assert issubclass(module.ManualSignalError, Exception)


def test_reporting_exposes_frozen_trade_dto_and_public_renderer() -> None:
    preview_module, trade_module = _reporting_modules()

    assert callable(preview_module.ReportContext)
    assert callable(preview_module.RiskLimitStatus)
    assert callable(trade_module.TradeReport)
    assert callable(trade_module.render_trade_report)


async def test_confirmed_signal_exposes_nonempty_outboxes_and_first_compatibility_view() -> None:
    harness = _harness()
    prepared = await _prepare(harness)

    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )

    assert hasattr(confirmed, "outboxes")
    assert isinstance(confirmed.outboxes, tuple)
    assert confirmed.outboxes
    assert confirmed.outbox is confirmed.outboxes[0]


async def test_confirmed_signal_rejects_an_empty_outbox_tuple() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )

    with pytest.raises(_manual_error_type(), match="confirmed_outboxes_required"):
        replace(confirmed, outboxes=())


async def test_fake_testnet_manual_signal_journey_reconciles_unknown_then_reports_safely() -> None:
    harness = _harness()

    prepared = await _prepare(harness)

    assert prepared.signal.status is SignalStatus.VALID
    assert prepared.signal.symbol == "SYN_USDT"
    assert prepared.signal.market_candidates == (MarketType.SPOT,)
    assert len(prepared.signal.excluded_spans) == 1
    assert "MUST_IGNORE_KRW" not in prepared.signal.canonical_order_fields.decode("utf-8")
    assert prepared.risk_decision.allowed
    assert prepared.preview.environment is TradingEnvironment.TESTNET
    assert prepared.preview.mode is TradingMode.MANUAL
    assert prepared.preview.market is MarketType.SPOT
    assert prepared.preview.budget == BUDGET
    assert prepared.preview.notional <= BUDGET
    assert (
        prepared.preview.notional + prepared.preview.quantity_residual_notional
        == BUDGET
    )
    assert prepared.preview.futures_margin is None
    assert harness.market_reader.calls == [("SYN_USDT", MarketType.SPOT, None)]

    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )

    assert len(confirmed.outboxes) == len(prepared.preview.entry_quantities) == 2
    assert harness.account_reader.calls == [
        ("SYN_USDT", MarketType.SPOT),
        ("SYN_USDT", MarketType.SPOT),
    ]
    assert harness.market_reader.calls == [
        ("SYN_USDT", MarketType.SPOT, None),
        ("SYN_USDT", MarketType.SPOT, None),
    ]
    assert confirmed.reservation.request.spot_budget == BUDGET
    assert confirmed.reservation.request.futures_margin == 0
    assert harness.reservations.active(prepared.preview.preview_id) is None
    assert harness.store.intents == [confirmed.intent]
    assert confirmed.intent.source_type == "MANUAL"
    assert confirmed.intent.environment == "TESTNET"
    assert confirmed.intent.market_type == "SPOT"
    assert confirmed.intent.budget_usdt == "400"
    assert tuple(message.submission_sequence for message in confirmed.outboxes) == (0, 1)
    assert len({message.exchange_order_id for message in confirmed.outboxes}) == 2
    assert all(message.exchange_order_id is not None for message in confirmed.outboxes)
    assert all(
        message.idempotency_key.startswith("gate-order:t-") for message in confirmed.outboxes
    )
    assert all(message.request_started_at is None for message in confirmed.outboxes)
    persisted_items = [
        await harness.store.outbox.get(message.outbox_id) for message in confirmed.outboxes
    ]
    persisted = tuple(persisted_items)
    assert persisted == confirmed.outboxes
    assert all(message.state is OutboxState.PENDING for message in persisted)
    assert all(message.intent_id == confirmed.intent.intent_id for message in persisted)
    assert all(
        message.authority == confirmed.intent.authority == AUTHORITY for message in persisted
    )
    assert len({message.payload_ref for message in persisted}) == 1
    envelope = harness.store.envelopes[persisted[0].payload_ref]
    assert harness.store.reservation_states[envelope.reservation_id] == "ACTIVE"
    assert envelope.intent_id == confirmed.intent.intent_id
    assert envelope.preview == prepared.preview
    assert envelope.risk_request == confirmed.reservation.request
    assert envelope.initial_risk_snapshot == _account_snapshot().risk_snapshot
    assert ManualPreSendEnvelope.from_canonical_bytes(envelope.to_canonical_bytes()) == envelope

    assert await harness.service.dispatch_once() is DispatchOutcome.ACKED
    delivered_first = await harness.store.outbox.get(confirmed.outboxes[0].outbox_id)
    pending_second = await harness.store.outbox.get(confirmed.outboxes[1].outbox_id)
    assert delivered_first.state is OutboxState.ACKED
    assert delivered_first.request_started_at == NOW
    assert pending_second.state is OutboxState.PENDING
    assert pending_second.request_started_at is None
    assert harness.store.reservation_states[envelope.reservation_id] == "SUBMITTED"
    assert harness.gate.submit_calls == 1
    assert harness.gate.unknown_results == 1
    assert harness.gate.reconcile_calls == 1
    assert harness.store.order_states[delivered_first.exchange_order_id] is OutboxState.ACKED
    assert harness.store.order_states[pending_second.exchange_order_id] is OutboxState.PENDING
    assert harness.store.audit_events == [
        (delivered_first.exchange_order_id, OutboxState.PENDING),
        (pending_second.exchange_order_id, OutboxState.PENDING),
        (delivered_first.exchange_order_id, OutboxState.UNKNOWN_IN_FLIGHT),
        (delivered_first.exchange_order_id, OutboxState.ACKED),
    ]

    assert await harness.service.dispatch_once() is DispatchOutcome.ACKED
    delivered = await harness.store.outbox.get(confirmed.outboxes[1].outbox_id)
    assert delivered.state is OutboxState.ACKED
    assert harness.gate.submit_calls == 2
    assert harness.gate.unknown_results == 2
    assert harness.gate.reconcile_calls == 2
    assert harness.store.order_states[delivered.exchange_order_id] is OutboxState.ACKED
    assert harness.store.audit_events[-2:] == [
        (delivered.exchange_order_id, OutboxState.UNKNOWN_IN_FLIGHT),
        (delivered.exchange_order_id, OutboxState.ACKED),
    ]
    spot_posts = [
        request
        for request in harness.gate.requests
        if request.method == "POST" and request.path == "/spot/orders"
    ]
    spot_bodies = [json.loads(request.body) for request in spot_posts]
    assert [D(body["amount"]) for body in spot_bodies] == list(envelope.preview.entry_quantities)
    assert [D(body["price"]) for body in spot_bodies] == list(envelope.preview.effective_entries)
    assert len({body["text"] for body in spot_bodies}) == 2
    assert all(body["currency_pair"] == envelope.symbol for body in spot_bodies)
    assert all(request.headers["SIGN"] for request in spot_posts)

    assert hasattr(harness.store, "gate_results")
    gate_result = harness.store.gate_results[delivered.exchange_order_id]
    assert delivered.external_reference == gate_result.result_hash
    rendered = _render_trade_report(prepared, confirmed, delivered, harness.store)
    assert gate_result.result_hash in rendered
    assert "TESTNET" in rendered
    assert "MANUAL" in rendered
    assert "SPOT" in rendered
    assert MASKED_ACCOUNT in rendered
    assert "OPEN" in rendered
    assert "HEALTHY" in rendered
    assert RAW_SIGNAL not in rendered
    assert HASHED_ACCOUNT not in rendered
    assert TELEGRAM_RECEIPT not in rendered
    assert NONCE not in rendered


async def test_perpetual_journey_binds_requested_leverage_and_futures_risk_inputs() -> None:
    harness = _harness(market_snapshot=_futures_market_snapshot())
    prepared = cast(
        PreparedManualSignal,
        await harness.router.prepare(
            principal=AUTHORIZED_PRINCIPAL,
            raw_text=RAW_FUTURES_SIGNAL,
            budget=D("100"),
            telegram_receipt_ref=TELEGRAM_RECEIPT,
        ),
    )

    assert prepared.preview.market is MarketType.PERPETUAL
    assert prepared.preview.leverage == D("2")
    assert prepared.preview.notional <= D("200")
    assert (
        prepared.preview.notional + prepared.preview.quantity_residual_notional
        == D("200")
    )
    assert prepared.preview.futures_margin == prepared.preview.notional / D("2")
    assert prepared.preview.trigger_basis == "MARK_PRICE"
    assert harness.market_reader.calls == [("SYN_USDT", MarketType.PERPETUAL, D("2"))]

    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )

    assert confirmed.intent.market_type == "PERPETUAL"
    assert confirmed.reservation.request.leverage == D("2")
    assert (
        confirmed.reservation.request.futures_margin
        == prepared.preview.futures_margin
    )
    assert harness.market_reader.calls[-1] == ("SYN_USDT", MarketType.PERPETUAL, D("2"))
    assert tuple(message.submission_sequence for message in confirmed.outboxes) == (0, 1)

    assert await harness.service.dispatch_once() is DispatchOutcome.ACKED
    assert harness.gate.submit_calls == 1
    first = await harness.store.outbox.get(confirmed.outboxes[0].outbox_id)
    second = await harness.store.outbox.get(confirmed.outboxes[1].outbox_id)
    assert first.state is OutboxState.ACKED
    assert second.state is OutboxState.PENDING

    assert await harness.service.dispatch_once() is DispatchOutcome.ACKED
    futures_posts = [
        request
        for request in harness.gate.requests
        if request.method == "POST" and request.path == "/futures/usdt/orders"
    ]
    futures_bodies = [json.loads(request.body) for request in futures_posts]
    assert [D(body["size"]) for body in futures_bodies] == list(prepared.preview.entry_quantities)
    assert [D(body["price"]) for body in futures_bodies] == list(prepared.preview.effective_entries)
    assert len({body["text"] for body in futures_bodies}) == 2
    assert all(body["reduce_only"] is False for body in futures_bodies)
    assert all(body["close"] is False for body in futures_bodies)


async def test_perpetual_confirmation_rejects_current_leverage_drift() -> None:
    harness = _harness(market_snapshot=_futures_market_snapshot())
    prepared = cast(
        PreparedManualSignal,
        await harness.router.prepare(
            principal=AUTHORIZED_PRINCIPAL,
            raw_text=RAW_FUTURES_SIGNAL,
            budget=D("100"),
            telegram_receipt_ref=TELEGRAM_RECEIPT,
        ),
    )
    harness.market_reader.value = replace(harness.market_reader.value, leverage=D("3"))

    with pytest.raises(_manual_error_type()) as captured:
        await _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        )

    assert _error_code(captured.value) == "selected_leverage_mismatch"
    assert harness.store.intents == []
    assert harness.reservations.active(prepared.preview.preview_id) is None


async def test_restart_reconstructed_pre_send_guard_accepts_exact_persisted_envelope() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    envelope = harness.store.envelopes[confirmed.outbox.payload_ref]

    decision = await _pre_send_guard(harness).check(
        payload_ref=confirmed.outbox.payload_ref,
        intent_id=confirmed.intent.intent_id,
        authority=confirmed.intent.authority,
    )

    assert decision.allowed
    assert decision.reason is PreSendReason.ALLOWED
    assert decision.fingerprint == envelope.fingerprint


async def test_confirmed_signal_with_stale_quote_is_poisoned_before_gate_send() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    harness.clock.advance(timedelta(seconds=3))
    assert await harness.service.dispatch_once() is DispatchOutcome.BLOCKED
    poisoned = await harness.store.outbox.get(confirmed.outbox.outbox_id)
    assert poisoned.state is OutboxState.POISON
    assert poisoned.poison_reason == "pre_send_quote_stale"
    envelope = harness.store.envelopes[confirmed.outbox.payload_ref]
    assert harness.store.reservation_states[envelope.reservation_id] == "RELEASED"
    assert harness.gate.submit_calls == 0


async def test_router_authenticates_before_market_reads_or_confirmation_consumption() -> None:
    harness = _harness()
    unauthorized = TelegramPrincipalEnvelope(
        principal_ref=_sha("different-principal"),
        chat_ref=AUTHORIZED_CHAT_REF,
        chat_type="private",
    )

    with pytest.raises(ManualTelegramRouterError, match="unauthorized_telegram_principal"):
        await harness.router.prepare(
            principal=unauthorized,
            raw_text=RAW_SIGNAL,
            budget=BUDGET,
            telegram_receipt_ref=TELEGRAM_RECEIPT,
        )
    assert harness.account_reader.calls == []
    assert harness.market_reader.calls == []

    prepared = await _prepare(harness)
    with pytest.raises(ManualTelegramRouterError, match="unauthorized_telegram_principal"):
        await harness.router.confirm(
            principal=unauthorized,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        )
    assert harness.store.intents == []

    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    assert harness.store.intents == [confirmed.intent]


@pytest.mark.parametrize(
    ("principal_ref", "chat_ref"),
    [
        (AUTHORIZED_PRINCIPAL_REF, AUTHORIZED_CHAT_REF),
        (_sha("fresh-issuer-principal"), _sha("fresh-issuer-chat")),
    ],
)
async def test_service_rejects_capability_from_every_unpaired_ingress_issuer(
    principal_ref: str,
    chat_ref: str,
) -> None:
    harness = _harness()
    forged_pair = create_manual_ingress_pair(
        principal_ref=principal_ref,
        chat_ref=chat_ref,
    )
    forged_ingress = forged_pair.issuer.issue()

    with pytest.raises(ManualIngressAuthorityError, match="authenticated_private_ingress_required"):
        await harness.service.prepare(
            raw_text=RAW_SIGNAL,
            budget=BUDGET,
            telegram_receipt_ref=TELEGRAM_RECEIPT,
            ingress=forged_ingress,
        )

    assert harness.account_reader.calls == []
    assert harness.market_reader.calls == []
    assert harness.store.intents == []


async def test_service_rejects_unpaired_ingress_before_confirmation_reads_or_persist() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    harness.account_reader.calls.clear()
    harness.market_reader.calls.clear()
    forged_pair = create_manual_ingress_pair(
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        chat_ref=AUTHORIZED_CHAT_REF,
    )

    with pytest.raises(ManualIngressAuthorityError, match="authenticated_private_ingress_required"):
        await harness.service.confirm(
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
            ingress=forged_pair.issuer.issue(),
        )

    assert harness.account_reader.calls == []
    assert harness.market_reader.calls == []
    assert harness.store.intents == []

    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    assert harness.store.intents == [confirmed.intent]


async def test_closed_submit_boundary_accepts_only_the_exact_consumed_command() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    confirmation_ref = _sha(prepared.confirmation.nonce)
    command = ClosedCommandEvidence(
        command_id=prepared.preview.preview_id,
        intent_id=confirmed.intent.intent_id,
        parser_result_hash=prepared.signal.order_fields_hash,
        preview_hash=prepared.preview.preview_hash,
        confirmation_ref=confirmation_ref,
    )
    confirmation = ConsumedConfirmationEvidence(confirmation_ref=confirmation_ref)

    assert (
        await harness.service.submit_confirmed(command, confirmation) == confirmed.intent.intent_id
    )

    with pytest.raises(_manual_error_type()) as captured:
        await harness.service.submit_confirmed(
            replace(command, preview_hash=_sha("different-preview")),
            confirmation,
        )
    assert _error_code(captured.value) == "confirmed_command_mismatch"

    with pytest.raises(_manual_error_type()) as captured:
        await harness.service.submit_confirmed(
            replace(command, command_id=str(UUID(int=999))),
            confirmation,
        )
    assert _error_code(captured.value) == "confirmed_command_not_found"


async def test_expired_confirmation_fails_before_reservation_or_persistence() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    harness.clock.advance(timedelta(seconds=61))

    with pytest.raises(_manual_error_type()) as captured:
        await _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        )

    assert _error_code(captured.value) == "confirmation_expired"
    assert harness.reservations.active(prepared.preview.preview_id) is None
    assert harness.store.intents == []


async def test_material_account_change_invalidates_confirmation_before_persistence() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    harness.account_reader.value = replace(
        harness.account_reader.value,
        account_state_hash=_sha("synthetic-account-state-v2"),
    )

    with pytest.raises(_manual_error_type()) as captured:
        await _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        )

    assert _error_code(captured.value) == "context_changed"
    assert harness.reservations.active(prepared.preview.preview_id) is None
    assert harness.store.intents == []


async def test_authority_change_does_not_consume_confirmation_or_create_intent() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    harness.account_reader.value = replace(
        harness.account_reader.value,
        authority=replace(AUTHORITY, live_epoch=AUTHORITY.live_epoch + 1),
    )

    with pytest.raises(_manual_error_type()) as captured:
        await _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        )
    assert _error_code(captured.value) == "authority_changed"
    assert harness.store.intents == []
    assert harness.reservations.active(prepared.preview.preview_id) is None
    assert (
        harness.store.confirmations[prepared.preview.preview_id].status
        is ConfirmationStatus.PENDING
    )

    harness.account_reader.value = replace(harness.account_reader.value, authority=AUTHORITY)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    assert harness.store.intents == [confirmed.intent]


async def test_live_lock_does_not_consume_confirmation_or_create_exposure() -> None:
    harness = _harness()
    harness.account_reader.value = replace(
        harness.account_reader.value,
        environment=TradingEnvironment.LIVE,
        live_locked=True,
    )
    prepared = await _prepare(harness)

    with pytest.raises(_manual_error_type()) as captured:
        await _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        )

    assert _error_code(captured.value) == "live_locked"
    assert harness.store.intents == []
    assert harness.reservations.active(prepared.preview.preview_id) is None
    assert (
        harness.store.confirmations[prepared.preview.preview_id].status
        is ConfirmationStatus.PENDING
    )


async def test_prepare_rejects_invalid_ingress_and_current_risk_before_confirmation() -> None:
    harness = _harness()

    with pytest.raises(_manual_error_type()) as rejected_signal:
        await harness.router.prepare(
            principal=AUTHORIZED_PRINCIPAL,
            raw_text="/KRW\nsymbol: MUST_IGNORE_KRW",
            budget=BUDGET,
            telegram_receipt_ref=TELEGRAM_RECEIPT,
        )
    assert _error_code(rejected_signal.value) == "signal_rejected"

    with pytest.raises(ManualTelegramRouterError) as rejected_receipt:
        await harness.router.prepare(
            principal=AUTHORIZED_PRINCIPAL,
            raw_text=RAW_SIGNAL,
            budget=BUDGET,
            telegram_receipt_ref="",
        )
    assert _error_code(rejected_receipt.value) == "telegram_receipt_ref_required"

    harness = _harness()
    harness.account_reader.value = replace(
        harness.account_reader.value,
        risk_snapshot=replace(harness.account_reader.value.risk_snapshot, spot_budget=D("1000")),
        risk_state_hash=_sha("synthetic-risk-state-denied"),
    )
    with pytest.raises(_manual_error_type()) as rejected_risk:
        await _prepare(harness)
    assert _error_code(rejected_risk.value) == "risk_rejected"


async def test_confirmation_replay_cannot_create_a_second_intent_or_outbox() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )

    duplicate = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )

    assert duplicate.intent == confirmed.intent
    assert harness.store.intents == [confirmed.intent]
    assert (await harness.store.outbox.get(confirmed.outbox.outbox_id)) == confirmed.outbox


async def test_restart_duplicate_reuses_durable_preview_nonce_and_intent() -> None:
    first_process = _harness()
    first_preview = await _prepare(first_process)

    second_process = _restart_harness(first_process)
    restarted_preview = await _prepare(second_process)
    assert restarted_preview.preview == first_preview.preview
    assert restarted_preview.confirmation == first_preview.confirmation

    confirmed = await _confirm(
        second_process,
        preview_id=restarted_preview.preview.preview_id,
        nonce=restarted_preview.confirmation.nonce,
    )
    third_process = _restart_harness(second_process)
    duplicate_preview = await _prepare(third_process)
    duplicate = await _confirm(
        third_process,
        preview_id=duplicate_preview.preview.preview_id,
        nonce=duplicate_preview.confirmation.nonce,
    )

    assert duplicate.intent == confirmed.intent
    assert third_process.store.intents == [confirmed.intent]


async def test_concurrent_confirmation_uses_one_durable_cas_and_one_intent() -> None:
    harness = _harness()
    prepared = await _prepare(harness)

    first, second = await asyncio.gather(
        _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        ),
        _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        ),
    )

    assert first.intent == second.intent
    assert harness.store.intents == [first.intent]
    assert harness.store.manual_audit_events.count("intent.persisted") == 1


async def test_parser_rejection_commits_receipt_audit_and_polling_watermark() -> None:
    harness = _harness()
    receipt_ref = _sha("parser-rejection-receipt")

    with pytest.raises(_manual_error_type()) as captured:
        await harness.router.prepare(
            principal=AUTHORIZED_PRINCIPAL,
            raw_text="/KRW\nsymbol: MUST_IGNORE_KRW",
            budget=BUDGET,
            telegram_receipt_ref=receipt_ref,
            update_id=20,
            received_at=NOW,
        )

    assert _error_code(captured.value) == "signal_rejected"
    assert harness.store.receipt_results[receipt_ref] == ReceiptResult(
        ReceiptOutcome.REJECTED,
        None,
        None,
    )
    assert harness.store.manual_audit_events == ["telegram.receipt.rejected"]
    assert await harness.router.next_polling_offset() == 21


async def test_failed_atomic_commit_never_reaches_gate() -> None:
    harness = _harness(fail_commit=True)
    prepared = await _prepare(harness)

    with pytest.raises(_manual_error_type()) as captured:
        await _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        )

    assert _error_code(captured.value) == "persistence_outcome_unknown"
    assert harness.store.intents == []
    assert harness.store.envelopes == {}
    assert harness.reservations.active(prepared.preview.preview_id) is None
    assert (
        harness.store.confirmations[prepared.preview.preview_id].status
        is ConfirmationStatus.PENDING
    )
    assert await harness.service.dispatch_once() is DispatchOutcome.EMPTY
    assert harness.gate.submit_calls == 0


async def test_lost_commit_ack_keeps_owner_reserved_while_durable_command_executes_once() -> None:
    harness = _harness(lose_commit_ack=True, rotate_nonce=True)
    prepared = await _prepare(harness)

    with pytest.raises(_manual_error_type()) as captured:
        await _confirm(
            harness,
            preview_id=prepared.preview.preview_id,
            nonce=prepared.confirmation.nonce,
        )

    assert _error_code(captured.value) == "persistence_outcome_unknown"
    assert len(harness.store.intents) == 1
    assert harness.reservations.active(prepared.preview.preview_id) is None
    assert await harness.service.dispatch_once() is DispatchOutcome.ACKED
    assert harness.gate.submit_calls == 1

    duplicate_prepared = await _prepare(harness)
    duplicate = await _confirm(
        harness,
        preview_id=duplicate_prepared.preview.preview_id,
        nonce=duplicate_prepared.confirmation.nonce,
    )
    assert duplicate.intent == harness.store.intents[0]
    assert harness.gate.submit_calls == 1


async def test_authority_epoch_mismatch_poison_marks_outbox_without_gate_call() -> None:
    harness = _harness()
    prepared = await _prepare(harness)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    harness.account_reader.value = replace(
        harness.account_reader.value,
        authority=replace(AUTHORITY, risk_policy_epoch=AUTHORITY.risk_policy_epoch + 1),
    )
    assert await harness.service.dispatch_once() is DispatchOutcome.BLOCKED
    poisoned = await harness.store.outbox.get(confirmed.outbox.outbox_id)
    assert poisoned.state is OutboxState.POISON
    assert poisoned.poison_reason == "authority_epoch_mismatch"
    envelope = harness.store.envelopes[confirmed.outbox.payload_ref]
    assert harness.store.reservation_states[envelope.reservation_id] == "RELEASED"
    assert harness.gate.submit_calls == 0


async def test_ambiguous_gate_reconciliation_stays_unknown_and_is_never_blindly_retried() -> None:
    harness = _harness(reconciliation_matches=2)
    prepared = await _prepare(harness)
    confirmed = await _confirm(
        harness,
        preview_id=prepared.preview.preview_id,
        nonce=prepared.confirmation.nonce,
    )
    assert len(confirmed.outboxes) == 2
    assert await harness.service.dispatch_once() is DispatchOutcome.UNKNOWN_IN_FLIGHT
    assert await harness.service.dispatch_once() is DispatchOutcome.EMPTY
    unresolved = await harness.store.outbox.get(confirmed.outboxes[0].outbox_id)
    withheld = await harness.store.outbox.get(confirmed.outboxes[1].outbox_id)
    assert unresolved.state is OutboxState.UNKNOWN_IN_FLIGHT
    assert withheld.state is OutboxState.PENDING
    assert withheld.request_started_at is None
    assert harness.gate.submit_calls == 1
    assert harness.gate.reconcile_calls == 1
    assert len(harness.gate.sent) == 1
    assert harness.gate.requests[0].method == "POST"
    assert harness.gate.requests[0].path == "/spot/orders"

    harness.clock.advance(timedelta(seconds=31))
    assert await harness.service.dispatch_once() is DispatchOutcome.UNKNOWN_IN_FLIGHT
    assert harness.gate.submit_calls == 1
    assert harness.gate.reconcile_calls == 2
    still_withheld = await harness.store.outbox.get(confirmed.outboxes[1].outbox_id)
    assert still_withheld.state is OutboxState.PENDING
    assert still_withheld.request_started_at is None
