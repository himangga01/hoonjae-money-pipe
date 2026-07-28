"""Deterministic orchestration for one confirmed manual trading signal."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from typing import Protocol, cast, final, runtime_checkable
from uuid import NAMESPACE_URL, uuid5

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.control.confirmation import (
    Confirmation,
    ConfirmationBook,
    ConfirmationError,
    ConfirmationNonceIssuer,
    ConfirmationStatus,
    IssuedConfirmation,
    confirmation_nonce_hash,
)
from money_pipe.control.telegram.authority import (
    ManualIngressCapability,
    ManualIngressIssuer,
    ManualIngressVerifier,
)
from money_pipe.domain.enums import MarketType
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.domain.values import canonical_decimal_text, ensure_utc
from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    _mint_order_authority,
)
from money_pipe.execution.dispatcher import (
    AuthorityProvider,
    Dispatcher,
    PreSendGuard,
)
from money_pipe.execution.gate_sender import (
    ManualGateSender,
    build_manual_gate_plan,
    manual_exchange_order_id,
)
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    OutboxKind,
    OutboxMessage,
    OutboxRepository,
)
from money_pipe.execution.pre_send import ManualPreSendEnvelope
from money_pipe.persistence.confirmation import (
    ConfirmAndPersistCommand,
    ConfirmAndPersistResult,
    DurableManualPreview,
    DurableConfirmationError,
    ManualCommandUnitOfWork,
    PersistDisposition,
    ReceiptOutcome,
    TelegramUpdateReceipt,
)
from money_pipe.persistence.repository import OrderIntentRecord, PersistenceContractError
from money_pipe.risk.policy import ManualRiskPolicy, RiskDecision, RiskSnapshot
from money_pipe.risk.preview import (
    FuturesPreviewInputs,
    OrderPreview,
    PreviewContext,
    PreviewError,
    PreviewRequest,
    Quote,
    TradingEnvironment,
    TradingMode,
    build_preview,
)
from money_pipe.risk.reservation import (
    ExposureReservation,
    ReservationBook,
)
from money_pipe.signals.models import ParsedSignal, SignalStatus
from money_pipe.signals.parser import parse_signal

_LIMIT_NAMES = (
    "aggregate_open_risk",
    "concurrent_manual_intents",
    "daily_loss",
    "drawdown",
    "futures_margin",
    "futures_notional",
    "leverage",
    "planned_loss",
    "spot_budget",
)
_MASKED_ACCOUNT = re.compile(r"[A-Za-z0-9._:-]{1,32}\*{3}[A-Za-z0-9._:-]{1,32}\Z")


class ManualSignalError(SafeDomainError):
    """Stable, secret-safe failure at the manual orchestration boundary."""


class ManualAccountSnapshot(Protocol):
    """Authoritative account and risk values required by this service."""

    @property
    def environment(self) -> TradingEnvironment: ...

    @property
    def hashed_account(self) -> str: ...

    @property
    def masked_account(self) -> str: ...

    @property
    def live_locked(self) -> bool: ...

    @property
    def authority(self) -> AuthorityEpochs: ...

    @property
    def equity(self) -> Decimal: ...

    @property
    def risk_policy_version(self) -> str: ...

    @property
    def risk_policy_hash(self) -> str: ...

    @property
    def account_state_hash(self) -> str: ...

    @property
    def risk_state_hash(self) -> str: ...

    @property
    def risk_snapshot(self) -> RiskSnapshot: ...


class ManualMarketSnapshot(Protocol):
    """Fresh selected-market metadata and quote used for preview binding."""

    @property
    def symbol(self) -> str: ...

    @property
    def base_asset(self) -> str: ...

    @property
    def market(self) -> MarketType: ...

    @property
    def metadata_hash(self) -> str: ...

    @property
    def quantity_quantum(self) -> Decimal: ...

    @property
    def price_tick(self) -> Decimal: ...

    @property
    def leverage(self) -> Decimal: ...

    @property
    def fee_rate(self) -> Decimal: ...

    @property
    def slippage_rate(self) -> Decimal: ...

    @property
    def quote(self) -> Quote: ...


@runtime_checkable
class FuturesManualMarketSnapshot(Protocol):
    """Optional futures-only extension of the selected-market snapshot."""

    @property
    def futures(self) -> FuturesPreviewInputs: ...

    @property
    def futures_execution_terms(self) -> FuturesExecutionTerms: ...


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
        message: tuple[OutboxMessage, ...],
        envelope: ManualPreSendEnvelope,
        *,
        capability: OrderAuthorityCapability,
    ) -> None: ...


class IdFactory(Protocol):
    def new(self, purpose: str) -> str: ...


@final
class _ManualExecutionRunner:
    """Seal order authority inside production-composed persistence and dispatch adapters."""

    __slots__ = ("__command_uow", "__dispatcher", "__order_authority")

    def __init__(
        self,
        *,
        command_uow: ManualCommandUnitOfWork | None = None,
        dispatcher_repository: OutboxRepository,
        authority_provider: AuthorityProvider,
        pre_send_guard: PreSendGuard,
        external_sender: ManualGateSender,
        dispatcher_owner_id: str,
        clock: Callable[[], datetime],
        unit_of_work: ManualCommandUnitOfWork | None = None,
    ) -> None:
        if type(external_sender) is not ManualGateSender:
            raise ManualSignalError("manual_gate_sender_required")
        candidate = command_uow or unit_of_work
        if candidate is None:
            raise ManualSignalError("manual_command_uow_required")
        self.__order_authority = _mint_order_authority()
        self.__command_uow = candidate
        self.__dispatcher = Dispatcher(
            repository=dispatcher_repository,
            authority=authority_provider,
            pre_send_guard=pre_send_guard,
            sender=external_sender,
            owner_id=dispatcher_owner_id,
            clock=clock,
        )

    async def confirm_and_persist(
        self,
        command: ConfirmAndPersistCommand,
    ) -> ConfirmAndPersistResult:
        return await self.__command_uow.confirm_and_persist(
            command,
            capability=self.__order_authority,
        )

    async def dispatch_once(self) -> object:
        return await self.__dispatcher.dispatch_once(capability=self.__order_authority)


@dataclass(frozen=True, slots=True)
class PreparedManualSignal:
    """Safe values returned after deterministic parsing, preview, and policy checks."""

    signal: ParsedSignal
    preview: OrderPreview
    confirmation: IssuedConfirmation
    risk_decision: RiskDecision


@dataclass(frozen=True, slots=True)
class ConfirmedManualSignal:
    """Atomically persisted manual intent and its active exposure reservation."""

    intent: OrderIntentRecord
    outboxes: tuple[OutboxMessage, ...]
    reservation: ExposureReservation

    def __post_init__(self) -> None:
        if (
            not isinstance(self.outboxes, tuple)
            or not self.outboxes
            or any(not isinstance(message, OutboxMessage) for message in self.outboxes)
        ):
            raise ManualSignalError("confirmed_outboxes_required")

    @property
    def outbox(self) -> OutboxMessage:
        """Expose the first leg temporarily for compatibility with existing callers."""
        return self.outboxes[0]


class ManualSignalService:
    """Prepare and consume exactly one state-bound manual signal confirmation."""

    __slots__ = (
        "_account_reader",
        "_clock",
        "_command_uow",
        "_execution_runner",
        "_id_factory",
        "_ingress_verifier",
        "_market_reader",
        "_nonce_issuer",
        "_reservation_book",
        "_risk_policy",
    )

    def __init__(
        self,
        *,
        account_reader: AccountReader,
        market_reader: MarketReader,
        risk_policy: ManualRiskPolicy,
        confirmation_book: ConfirmationBook | None = None,
        reservation_book: ReservationBook,
        unit_of_work: IntentOutboxWriter | ManualCommandUnitOfWork | None = None,
        manual_command_uow: ManualCommandUnitOfWork | None = None,
        nonce_issuer: ConfirmationNonceIssuer | None = None,
        ingress_verifier: ManualIngressVerifier,
        dispatcher_repository: OutboxRepository,
        authority_provider: AuthorityProvider,
        pre_send_guard: PreSendGuard,
        external_sender: ManualGateSender,
        dispatcher_owner_id: str,
        id_factory: IdFactory,
        clock: Callable[[], datetime],
    ) -> None:
        self._account_reader = account_reader
        self._market_reader = market_reader
        self._risk_policy = risk_policy
        del confirmation_book
        self._reservation_book = reservation_book
        candidate = manual_command_uow
        if candidate is None and unit_of_work is not None and all(
            callable(getattr(unit_of_work, name, None))
            for name in (
                "reject_receipt",
                "issue_preview",
                "load_pending",
                "confirm_and_persist",
                "result_by_receipt_or_preview",
                "next_polling_offset",
            )
        ):
            candidate = cast(ManualCommandUnitOfWork, unit_of_work)
        if candidate is None:
            raise ManualSignalError("manual_command_uow_required")
        if nonce_issuer is None or not isinstance(
            nonce_issuer,
            ConfirmationNonceIssuer,
        ):
            raise ManualSignalError("confirmation_nonce_issuer_required")
        self._command_uow = candidate
        self._nonce_issuer = nonce_issuer
        if type(ingress_verifier) is not ManualIngressVerifier:
            raise ManualSignalError("paired_ingress_verifier_required")
        self._ingress_verifier = ingress_verifier
        self._execution_runner = _ManualExecutionRunner(
            command_uow=candidate,
            dispatcher_repository=dispatcher_repository,
            authority_provider=authority_provider,
            pre_send_guard=pre_send_guard,
            external_sender=external_sender,
            dispatcher_owner_id=dispatcher_owner_id,
            clock=clock,
        )
        self._id_factory = id_factory
        self._clock = clock

    async def prepare(
        self,
        *,
        raw_text: str,
        budget: Decimal,
        receipt: TelegramUpdateReceipt | None = None,
        telegram_receipt_ref: str | None = None,
        ingress: ManualIngressCapability,
    ) -> PreparedManualSignal:
        """Persist a receipt, parse once, and durably issue a restart-safe preview."""
        authenticated = self._ingress_verifier.verify(ingress)
        now = self._now()
        if receipt is None:
            receipt = _legacy_receipt(
                telegram_receipt_ref=telegram_receipt_ref,
                principal_ref=authenticated.principal_ref,
                chat_ref=authenticated.chat_ref,
                received_at=now,
                update_kind="MESSAGE",
                callback_query_ref=None,
            )
        _require_receipt_principal(receipt, authenticated)
        signal = parse_signal(raw_text)
        source_hash = _source_hash(raw_text)
        if signal.status is not SignalStatus.VALID:
            try:
                await self._command_uow.reject_receipt(
                    receipt,
                    source_hash=source_hash,
                    parser_result_hash=signal.order_fields_hash,
                    error_codes=tuple(
                        sorted({code.value.lower() for code in signal.error_codes})
                    ),
                    recorded_at=now,
                )
            except DurableConfirmationError as error:
                raise ManualSignalError(str(error)) from None
            raise ManualSignalError("signal_rejected")
        if (
            signal.symbol is None
            or signal.direction is None
            or signal.stop is None
            or signal.current_price_condition is None
            or len(signal.market_candidates) != 1
        ):
            raise ManualSignalError("signal_rejected")

        try:
            existing = await self._command_uow.result_by_receipt_or_preview(
                telegram_receipt_ref=receipt.telegram_receipt_ref,
            )
        except DurableConfirmationError as error:
            raise ManualSignalError(str(error)) from None
        if existing is not None:
            if existing.outcome is ReceiptOutcome.REJECTED:
                raise ManualSignalError("signal_rejected")
            if existing.preview_id is None:
                raise ManualSignalError("durable_preview_not_found")
            durable = await _load_durable_preview(
                self._command_uow,
                existing.preview_id,
            )
            if (
                durable is None
                or durable.parser_result_hash != signal.order_fields_hash
                or durable.principal_ref != authenticated.principal_ref
                or durable.chat_ref != authenticated.chat_ref
            ):
                raise ManualSignalError("receipt_preview_conflict")
            nonce = self._nonce_issuer.issue(
                telegram_receipt_ref=receipt.telegram_receipt_ref,
                preview_id=durable.preview.preview_id,
            )
            return PreparedManualSignal(
                signal,
                durable.preview,
                IssuedConfirmation(
                    nonce=nonce,
                    preview_id=durable.preview.preview_id,
                    expires_at=durable.preview.expires_at,
                ),
                _decision_from_preview(durable.preview),
            )

        market_type = signal.market_candidates[0]
        market = await self._select_market(
            symbol=signal.symbol,
            market=market_type,
            selected_leverage=signal.selected_leverage,
        )
        account = await self._load_account(symbol=signal.symbol, market=market_type)
        if market.symbol != signal.symbol or market.market is not market_type:
            raise ManualSignalError("selected_market_mismatch")
        if market_type is MarketType.PERPETUAL and market.leverage != signal.selected_leverage:
            raise ManualSignalError("selected_leverage_mismatch")
        if not is_canonical_sha256_reference(account.hashed_account):
            raise ManualSignalError("account_identity_required")
        if (
            not isinstance(account.masked_account, str)
            or _MASKED_ACCOUNT.fullmatch(account.masked_account) is None
        ):
            raise ManualSignalError("masked_account_required")
        if not all(
            is_canonical_sha256_reference(value)
            for value in (
                account.risk_policy_hash,
                account.account_state_hash,
                account.risk_state_hash,
                market.metadata_hash,
            )
        ):
            raise ManualSignalError("canonical_state_reference_required")
        if account.risk_policy_version != "MANUAL_V1":
            raise ManualSignalError("manual_v1_policy_required")
        preview_id = self._new_id("preview")
        request = _preview_request(
            preview_id=preview_id,
            signal=signal,
            budget=budget,
            market=market,
            account=account,
            created_at=now,
            utilization=_empty_limit_view(),
            remaining=_empty_limit_view(),
        )
        try:
            draft = build_preview(request)
        except PreviewError as error:
            raise ManualSignalError(str(error)) from None
        decision = self._risk_policy.evaluate(
            draft.to_risk_request(equity=account.equity),
            account.risk_snapshot,
        )
        if not decision.allowed:
            raise ManualSignalError("risk_rejected")
        try:
            preview = build_preview(
                replace(
                    request,
                    limit_utilization=_limit_view(
                        decision.utilization,
                        rounding=ROUND_CEILING,
                    ),
                    limit_remaining=_limit_view(
                        decision.remaining,
                        rounding=ROUND_FLOOR,
                    ),
                )
            )
            nonce = self._nonce_issuer.issue(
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
                confirmed_at=now,
            )
        except (PreviewError, ConfirmationError) as error:
            raise ManualSignalError(str(error)) from None
        try:
            issued = await self._command_uow.issue_preview(
                receipt,
                DurableManualPreview(
                    preview=preview,
                    parser_result_hash=signal.order_fields_hash,
                    authority=account.authority,
                    hashed_account=account.hashed_account,
                    principal_ref=authenticated.principal_ref,
                    chat_ref=authenticated.chat_ref,
                ),
                confirmation,
                source_hash=source_hash,
                recorded_at=now,
            )
        except DurableConfirmationError as error:
            raise ManualSignalError(str(error)) from None
        if issued.disposition is PersistDisposition.OUTCOME_UNKNOWN:
            raise ManualSignalError("persistence_outcome_unknown")
        return PreparedManualSignal(
            signal,
            preview,
            IssuedConfirmation(
                nonce=nonce,
                preview_id=preview.preview_id,
                expires_at=preview.expires_at,
            ),
            decision,
        )

    def require_ingress_issuer(self, issuer: ManualIngressIssuer) -> None:
        """Bind router construction to the exact issuer paired with this service."""
        self._ingress_verifier.require_issuer(issuer)

    async def confirm(
        self,
        *,
        preview_id: str,
        nonce: str,
        receipt: TelegramUpdateReceipt | None = None,
        ingress: ManualIngressCapability,
    ) -> ConfirmedManualSignal:
        """Validate current authority before atomically consuming and persisting."""
        authenticated = self._ingress_verifier.verify(ingress)
        pending = await _load_durable_preview(self._command_uow, preview_id)
        if pending is None:
            raise ManualSignalError("preview_not_found")
        if (
            authenticated.principal_ref != pending.principal_ref
            or authenticated.chat_ref != pending.chat_ref
        ):
            raise ManualSignalError("confirmation_principal_mismatch")
        preview = pending.preview
        account = await self._load_account(symbol=preview.symbol, market=preview.market)
        market = await self._select_market(
            symbol=preview.symbol,
            market=preview.market,
            selected_leverage=(
                preview.leverage if preview.market is MarketType.PERPETUAL else None
            ),
        )
        current_context = PreviewContext(
            metadata_hash=market.metadata_hash,
            risk_state_hash=account.risk_state_hash,
            account_state_hash=account.account_state_hash,
        )
        now = self._now()
        if preview.market is MarketType.PERPETUAL and market.leverage != preview.leverage:
            raise ManualSignalError("selected_leverage_mismatch")
        if account.authority != pending.authority:
            raise ManualSignalError("authority_changed")
        if (
            current_context.context_hash != preview.context_hash
            or account.environment is not preview.environment
            or not is_canonical_sha256_reference(account.hashed_account)
            or account.hashed_account != pending.hashed_account
            or account.masked_account != preview.masked_subaccount
            or account.live_locked != preview.live_locked
            or account.risk_policy_version != preview.risk_policy_version
            or account.risk_policy_hash != preview.risk_policy_hash
            or market.symbol != preview.symbol
            or market.market is not preview.market
            or market.base_asset != preview.base_asset
        ):
            raise ManualSignalError("context_changed")
        if account.environment is TradingEnvironment.LIVE and account.live_locked:
            raise ManualSignalError("live_locked")

        request = preview.to_risk_request(equity=account.equity)
        decision = self._risk_policy.evaluate(request, account.risk_snapshot)
        if not decision.allowed:
            raise ManualSignalError("risk_rejected")
        if receipt is None:
            receipt = _legacy_receipt(
                telegram_receipt_ref=None,
                principal_ref=authenticated.principal_ref,
                chat_ref=authenticated.chat_ref,
                received_at=now,
                update_kind="CALLBACK_QUERY",
                callback_query_ref=confirmation_nonce_hash(nonce),
                preview_id=preview.preview_id,
            )
        _require_receipt_principal(receipt, authenticated)
        nonce_hash = confirmation_nonce_hash(nonce)
        try:
            intent, payload_ref = self._intent_and_payload_ref(
                preview=preview,
                account=account,
                now=preview.created_at,
            )
            envelope = ManualPreSendEnvelope.seal(
                payload_ref=payload_ref,
                intent_id=intent.intent_id,
                reservation_id=_stable_id(
                    preview.preview_id,
                    "reservation",
                ),
                authority=account.authority,
                hashed_account=account.hashed_account,
                preview=preview,
                risk_request=request,
                initial_equity=account.equity,
                initial_risk_snapshot=account.risk_snapshot,
            )
            plan = build_manual_gate_plan(envelope)
            outboxes = tuple(
                OutboxMessage.pending(
                    outbox_id=_stable_id(
                        preview.preview_id,
                        "outbox",
                        index=leg.index,
                    ),
                    intent_id=intent.intent_id,
                    idempotency_key=f"gate-order:{leg.identity.client_text}",
                    kind=OutboxKind.GATE_ORDER,
                    payload_ref=payload_ref,
                    exposure_increasing=True,
                    authority=account.authority,
                    created_at=preview.created_at,
                    next_retry_at=preview.created_at,
                    exchange_order_id=manual_exchange_order_id(leg.identity),
                    submission_sequence=leg.index,
                )
                for leg in plan.legs
            )
            persisted = await self._execution_runner.confirm_and_persist(
                ConfirmAndPersistCommand(
                    receipt=receipt,
                    preview_id=preview.preview_id,
                    nonce_hash=nonce_hash,
                    current_quote=market.quote,
                    current_context=current_context,
                    expected_authority=account.authority,
                    intent=intent,
                    outboxes=outboxes,
                    envelope=envelope,
                    occurred_at=now,
                )
            )
        except ConfirmationError as error:
            raise ManualSignalError(str(error)) from None
        except PersistenceContractError as error:
            raise ManualSignalError(str(error)) from None
        except DurableConfirmationError as error:
            raise ManualSignalError(str(error)) from None
        except Exception:
            raise ManualSignalError("persistence_outcome_unknown") from None
        if persisted.disposition is PersistDisposition.OUTCOME_UNKNOWN:
            raise ManualSignalError("persistence_outcome_unknown")
        reservation = ExposureReservation(
            preview.preview_id,
            (
                request.market,
                request.base_asset
                if request.market is MarketType.SPOT
                else request.symbol,
            ),
            request,
        )
        return ConfirmedManualSignal(intent, outboxes, reservation)

    async def submit_confirmed(self, command: object, confirmation: object) -> str:
        """Resolve a closed command only through its durable consumed result."""
        command_id = _text_attribute(command, "command_id", "closed_manual_command_required")
        intent_id = _text_attribute(command, "intent_id", "closed_manual_command_required")
        parser_hash = _text_attribute(
            command,
            "parser_result_hash",
            "closed_manual_command_required",
        )
        preview_hash = _text_attribute(command, "preview_hash", "closed_manual_command_required")
        command_confirmation = _text_attribute(
            command,
            "confirmation_ref",
            "closed_manual_command_required",
        )
        confirmation_ref = _text_attribute(
            confirmation,
            "confirmation_ref",
            "consumed_confirmation_required",
        )
        if command_confirmation != confirmation_ref:
            raise ManualSignalError("confirmed_command_mismatch")
        durable = await _load_durable_preview(self._command_uow, command_id)
        if durable is None:
            raise ManualSignalError("confirmed_command_not_found")
        if (
            durable.parser_result_hash != parser_hash
            or durable.preview.preview_hash != preview_hash
        ):
            raise ManualSignalError("confirmed_command_mismatch")
        try:
            receipt_ref = getattr(command, "telegram_receipt_ref", confirmation_ref)
        except Exception:
            receipt_ref = confirmation_ref
        if not is_canonical_sha256_reference(receipt_ref):
            raise ManualSignalError("closed_manual_command_required")
        result = await self._command_uow.result_by_receipt_or_preview(
            telegram_receipt_ref=receipt_ref,
            preview_id=command_id,
        )
        if (
            result is None
            or result.outcome is not ReceiptOutcome.INTENT_PERSISTED
            or result.intent_id != intent_id
        ):
            raise ManualSignalError("confirmed_command_not_found")
        return intent_id

    async def dispatch_once(self) -> object:
        """Dispatch through the internally composed, authority-sealed runner."""
        return await self._execution_runner.dispatch_once()

    async def next_polling_offset(self) -> int:
        """Expose only the durable committed Telegram watermark."""
        try:
            return await self._command_uow.next_polling_offset()
        except DurableConfirmationError as error:
            raise ManualSignalError(str(error)) from None

    async def _load_account(self, *, symbol: str, market: MarketType) -> ManualAccountSnapshot:
        try:
            return await self._account_reader.load(symbol=symbol, market=market)
        except Exception:
            raise ManualSignalError("account_read_failed") from None

    async def _select_market(
        self,
        *,
        symbol: str,
        market: MarketType,
        selected_leverage: Decimal | None,
    ) -> ManualMarketSnapshot:
        try:
            return await self._market_reader.select(
                symbol=symbol,
                market=market,
                selected_leverage=selected_leverage,
            )
        except Exception:
            raise ManualSignalError("market_read_failed") from None

    def _now(self) -> datetime:
        try:
            return ensure_utc(self._clock())
        except Exception:
            raise ManualSignalError("utc_clock_required") from None

    def _new_id(self, purpose: str) -> str:
        try:
            value = self._id_factory.new(purpose)
        except Exception:
            raise ManualSignalError("identifier_generation_failed") from None
        if not isinstance(value, str) or not value:
            raise ManualSignalError("identifier_generation_failed")
        return value

    def _intent_and_payload_ref(
        self,
        *,
        preview: OrderPreview,
        account: ManualAccountSnapshot,
        now: datetime,
    ) -> tuple[OrderIntentRecord, str]:
        intent_id = _stable_id(preview.preview_id, "intent")
        intent = OrderIntentRecord(
            intent_id=intent_id,
            correlation_id=_stable_id(preview.preview_id, "correlation"),
            source_type="MANUAL",
            environment=preview.environment.value,
            hashed_account=account.hashed_account,
            market_type=preview.market.value,
            symbol=preview.symbol,
            base_asset=preview.base_asset,
            direction=preview.direction.value,
            budget_usdt=canonical_decimal_text(preview.budget),
            planned_loss=canonical_decimal_text(
                max(preview.planned_loss, preview.gap_stressed_loss)
            ),
            risk_policy_id=str(uuid5(NAMESPACE_URL, preview.risk_policy_hash)),
            execution_attestation_id=account.authority.execution_attestation_id,
            live_epoch=account.authority.live_epoch,
            risk_policy_epoch=account.authority.risk_policy_epoch,
            created_at=now,
        )
        return intent, f"payload:{_stable_id(preview.preview_id, 'payload')}"


class ManualTradingService(ManualSignalService):
    """Named public authority boundary used by the authenticated Telegram router."""


def _preview_request(
    *,
    preview_id: str,
    signal: ParsedSignal,
    budget: Decimal,
    market: ManualMarketSnapshot,
    account: ManualAccountSnapshot,
    created_at: datetime,
    utilization: tuple[tuple[str, Decimal], ...],
    remaining: tuple[tuple[str, Decimal], ...],
) -> PreviewRequest:
    if signal.direction is None or signal.stop is None or signal.current_price_condition is None:
        raise ManualSignalError("signal_rejected")
    if isinstance(market, FuturesManualMarketSnapshot):
        futures = market.futures
        futures_execution_terms = market.futures_execution_terms
    else:
        futures = None
        futures_execution_terms = None
    return PreviewRequest(
        preview_id=preview_id,
        environment=account.environment,
        mode=TradingMode.MANUAL,
        market=market.market,
        direction=signal.direction,
        base_asset=market.base_asset,
        symbol=market.symbol,
        masked_subaccount=account.masked_account,
        live_locked=account.live_locked,
        live_epoch=account.authority.live_epoch,
        risk_policy_version=account.risk_policy_version,
        risk_policy_hash=account.risk_policy_hash,
        limit_utilization=utilization,
        limit_remaining=remaining,
        budget=budget,
        quantity_quantum=market.quantity_quantum,
        price_tick=market.price_tick,
        quoted_entries=tuple(item.value for item in signal.entries),
        targets=tuple(item.value for item in signal.targets),
        stop_price=signal.stop.value,
        leverage=market.leverage,
        fee_rate=market.fee_rate,
        slippage_rate=market.slippage_rate,
        current_price_condition=signal.current_price_condition,
        quote=market.quote,
        context=PreviewContext(
            metadata_hash=market.metadata_hash,
            risk_state_hash=account.risk_state_hash,
            account_state_hash=account.account_state_hash,
        ),
        created_at=created_at,
        futures=futures,
        futures_execution_terms=futures_execution_terms,
    )


def _empty_limit_view() -> tuple[tuple[str, Decimal], ...]:
    return tuple((name, Decimal(0)) for name in _LIMIT_NAMES)


def _limit_view(
    values: dict[str, Decimal],
    *,
    rounding: str,
) -> tuple[tuple[str, Decimal], ...]:
    if frozenset(values) != frozenset(_LIMIT_NAMES):
        raise ManualSignalError("manual_v1_limit_view_required")
    with localcontext() as context:
        context.prec = 32
        context.rounding = rounding
        return tuple((name, +values[name]) for name in _LIMIT_NAMES)


async def _load_durable_preview(
    unit_of_work: ManualCommandUnitOfWork,
    preview_id: str,
) -> DurableManualPreview | None:
    pending = await unit_of_work.load_pending(preview_id)
    if pending is not None:
        return pending
    loader = getattr(unit_of_work, "load_preview", None)
    if not callable(loader):
        return None
    value = await loader(preview_id)
    return value if isinstance(value, DurableManualPreview) else None


def _legacy_receipt(
    *,
    telegram_receipt_ref: str | None,
    principal_ref: str,
    chat_ref: str,
    received_at: datetime,
    update_kind: str,
    callback_query_ref: str | None,
    preview_id: str | None = None,
) -> TelegramUpdateReceipt:
    if telegram_receipt_ref is None:
        canonical = (
            "LEGACY_TELEGRAM_RECEIPT_V1|"
            + update_kind
            + "|"
            + (callback_query_ref or "")
            + "|"
            + (preview_id or "")
        ).encode("utf-8")
        telegram_receipt_ref = "sha256:" + hashlib.sha256(canonical).hexdigest()
    if not is_canonical_sha256_reference(telegram_receipt_ref):
        raise ManualSignalError("telegram_receipt_ref_required")
    digest = telegram_receipt_ref.removeprefix("sha256:")
    return TelegramUpdateReceipt(
        update_id=int(digest[:15], 16),
        update_kind=update_kind,
        callback_query_ref=callback_query_ref,
        telegram_receipt_ref=telegram_receipt_ref,
        principal_ref=principal_ref,
        chat_ref=chat_ref,
        received_at=received_at,
    )


def _require_receipt_principal(
    receipt: TelegramUpdateReceipt,
    ingress: ManualIngressCapability,
) -> None:
    if (
        not isinstance(receipt, TelegramUpdateReceipt)
        or receipt.principal_ref != ingress.principal_ref
        or receipt.chat_ref != ingress.chat_ref
    ):
        raise ManualSignalError("telegram_receipt_principal_mismatch")


def _source_hash(raw_text: object) -> str:
    canonical = (
        raw_text.encode("utf-8")
        if isinstance(raw_text, str)
        else b"INVALID_TELEGRAM_TEXT"
    )
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _decision_from_preview(preview: OrderPreview) -> RiskDecision:
    return RiskDecision(
        allowed=True,
        codes=(),
        utilization=dict(preview.limit_utilization),
        remaining=dict(preview.limit_remaining),
    )


def _stable_id(
    preview_id: str,
    purpose: str,
    *,
    index: int | None = None,
) -> str:
    suffix = "" if index is None else f":{index}"
    return str(
        uuid5(
            NAMESPACE_URL,
            f"money-pipe:manual-command:{preview_id}:{purpose}{suffix}",
        )
    )


def _text_attribute(value: object, name: str, error_code: str) -> str:
    try:
        attribute = getattr(value, name)
    except Exception:
        raise ManualSignalError(error_code) from None
    if not isinstance(attribute, str) or not attribute:
        raise ManualSignalError(error_code)
    return attribute
