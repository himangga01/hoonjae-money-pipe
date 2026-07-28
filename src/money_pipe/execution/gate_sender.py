"""Capability-bound Gate sender derived only from a sealed manual payload."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

from money_pipe.config import Environment, is_canonical_sha256_reference
from money_pipe.domain.enums import (
    MarketType,
    OrderLegType,
    OrderSide,
    PositionDirection,
    SubmissionAction,
    VenueQuantityUnit,
)
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import canonical_decimal_text, ensure_utc
from money_pipe.exchange.gate.client import (
    GateApiError,
    GateDefinitiveRejectionError,
    GateRestClient,
)
from money_pipe.exchange.gate.models import (
    FuturesFill,
    FuturesOrder,
    FuturesOrderReconciliationState,
    FuturesOrderSubmission,
    GateContractError,
    SpotFill,
    SpotOrder,
    SpotOrderReconciliationState,
    SpotOrderSubmission,
)
from money_pipe.exchange.gate.signing import GateSigningError
from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    require_order_authority,
)
from money_pipe.execution.dispatcher import SendResult
from money_pipe.execution.gate_result import (
    GateCost,
    GateCostKind,
    GateOrderDisposition,
    GateOrderReadResult,
    GateOrderResult,
    GateOrderResultError,
    GateSubmissionOutcome,
    GateVenueState,
    NormalizedGateFill,
    VenueOrderState,
)
from money_pipe.execution.reconciliation import ReconciliationContext
from money_pipe.execution.identity import (
    LogicalSubmission,
    LogicalSubmissionIdentity,
    LogicalSubmissionRegistry,
)
from money_pipe.execution.outbox import OutboxKind, OutboxMessage
from money_pipe.execution.pre_send import ManualPreSendEnvelope
from money_pipe.risk.preview import TradingEnvironment


class ManualGateSenderError(SafeDomainError):
    """Stable failure before or during an exact manual Gate submission."""


class ManualPayloadStore(Protocol):
    async def get(self, payload_ref: str) -> ManualPreSendEnvelope | None: ...


class ManualGateOrderReader:
    """Rebuild one sealed leg and reconcile it by Gate ID when available."""

    __slots__ = ("_client", "_payload_store")

    def __init__(
        self,
        *,
        payload_store: ManualPayloadStore,
        client: GateRestClient,
    ) -> None:
        self._payload_store = payload_store
        self._client = client

    async def read_order(
        self,
        context: ReconciliationContext,
    ) -> GateOrderReadResult:
        if (
            not isinstance(context, ReconciliationContext)
            or context.payload_ref is None
            or context.submission_sequence is None
            or context.request_started_at is None
            or context.fixed_request_expiry is None
        ):
            return GateOrderReadResult(
                outcome=GateSubmissionOutcome.READ_UNAVAILABLE,
                error_label="RECONCILIATION_CONTEXT_INCOMPLETE",
            )
        envelope = await self._payload_store.get(context.payload_ref)
        if envelope is None:
            return GateOrderReadResult(
                outcome=GateSubmissionOutcome.READ_UNAVAILABLE,
                error_label="PAYLOAD_UNAVAILABLE",
            )
        plan = build_manual_gate_plan(envelope)
        if context.submission_sequence >= len(plan.legs):
            return GateOrderReadResult(
                outcome=GateSubmissionOutcome.READ_UNAVAILABLE,
                error_label="RECONCILIATION_CONTEXT_MISMATCH",
            )
        leg = plan.legs[context.submission_sequence]
        if (
            manual_exchange_order_id(leg.identity) != context.exchange_order_id
            or leg.identity.client_text != context.client_text
        ):
            return GateOrderReadResult(
                outcome=GateSubmissionOutcome.READ_UNAVAILABLE,
                error_label="RECONCILIATION_CONTEXT_MISMATCH",
            )
        expiry = ensure_utc(context.fixed_request_expiry)
        request_expiry_ms = (
            int(expiry.timestamp()) * 1_000 + expiry.microsecond // 1_000
        )
        if leg.spot_order is not None:
            return await self._client.reconcile_spot_order(
                leg.spot_order,
                identity=leg.identity,
                sent_at=ensure_utc(context.request_started_at),
                request_expiry_ms=request_expiry_ms,
                gate_order_id=context.gate_order_id,
            )
        if leg.futures_order is None:
            return GateOrderReadResult(
                outcome=GateSubmissionOutcome.READ_UNAVAILABLE,
                error_label="RECONCILIATION_CONTEXT_MISMATCH",
            )
        return await self._client.reconcile_futures_order(
            leg.futures_order,
            identity=leg.identity,
            sent_at=ensure_utc(context.request_started_at),
            request_expiry_ms=request_expiry_ms,
            gate_order_id=context.gate_order_id,
        )


def manual_leg_id(identity: LogicalSubmissionIdentity) -> str:
    """Return the deterministic durable leg UUID for one logical identity."""
    _require_identity(identity)
    return str(uuid5(NAMESPACE_URL, "money-pipe:manual-leg:" + identity.full_hash))


def manual_exchange_order_id(identity: LogicalSubmissionIdentity) -> str:
    """Return the deterministic exchange-order UUID for one logical identity."""
    _require_identity(identity)
    return str(
        uuid5(
            NAMESPACE_URL,
            "money-pipe:manual-exchange-order:" + identity.full_hash,
        )
    )


@dataclass(frozen=True, slots=True)
class ManualGateLeg:
    """One identity-bound entry leg with exactly one market-specific DTO."""

    index: int
    identity: LogicalSubmissionIdentity
    spot_order: SpotOrder | None
    futures_order: FuturesOrder | None
    quantity_unit: VenueQuantityUnit = VenueQuantityUnit.BASE_ASSET
    quanto_multiplier: Decimal = Decimal(1)

    def __post_init__(self) -> None:
        if isinstance(self.index, bool) or not isinstance(self.index, int) or self.index < 0:
            raise ManualGateSenderError("nonnegative_gate_leg_index_required")
        if not isinstance(self.identity, LogicalSubmissionIdentity):
            raise ManualGateSenderError("logical_submission_identity_required")
        if (self.spot_order is None) == (self.futures_order is None):
            raise ManualGateSenderError("single_gate_order_dto_required")
        if not isinstance(self.quantity_unit, VenueQuantityUnit):
            raise ManualGateSenderError("venue_quantity_unit_required")
        if (
            not isinstance(self.quanto_multiplier, Decimal)
            or not self.quanto_multiplier.is_finite()
            or self.quanto_multiplier <= 0
        ):
            raise ManualGateSenderError("positive_quanto_multiplier_required")
        if (
            self.quantity_unit is VenueQuantityUnit.BASE_ASSET
            and self.quanto_multiplier != Decimal(1)
        ):
            raise ManualGateSenderError("base_asset_multiplier_must_be_one")
        if self.spot_order is not None and self.quantity_unit is not VenueQuantityUnit.BASE_ASSET:
            raise ManualGateSenderError("spot_quantity_binding_mismatch")
        if self.futures_order is not None and self.quantity_unit is not VenueQuantityUnit.CONTRACT:
            raise ManualGateSenderError("futures_quantity_binding_mismatch")


@dataclass(frozen=True, slots=True)
class VerifiedManualGatePlan:
    """Deterministic entry plan reconstructed from one canonical envelope."""

    payload_ref: str
    intent_id: str
    envelope_fingerprint: str
    plan_hash: str
    legs: tuple[ManualGateLeg, ...]

    def __post_init__(self) -> None:
        if not is_canonical_sha256_reference(self.envelope_fingerprint):
            raise ManualGateSenderError("canonical_envelope_fingerprint_required")
        if not is_canonical_sha256_reference(self.plan_hash):
            raise ManualGateSenderError("canonical_gate_plan_hash_required")
        if not isinstance(self.legs, tuple) or not self.legs:
            raise ManualGateSenderError("gate_plan_legs_required")
        if tuple(leg.index for leg in self.legs) != tuple(range(len(self.legs))):
            raise ManualGateSenderError("canonical_gate_leg_order_required")


def build_manual_gate_plan(envelope: ManualPreSendEnvelope) -> VerifiedManualGatePlan:
    """Derive every entry identity and order DTO from sealed preview values only."""
    if not isinstance(envelope, ManualPreSendEnvelope):
        raise ManualGateSenderError("manual_pre_send_envelope_required")
    try:
        envelope.verify()
    except Exception:
        raise ManualGateSenderError("manual_pre_send_envelope_invalid") from None
    if envelope.environment is not TradingEnvironment.TESTNET:
        raise ManualGateSenderError("testnet_gate_plan_required")
    preview = envelope.preview
    if not (
        len(preview.effective_entries)
        == len(preview.venue_entry_quantities)
        == len(preview.economic_base_entry_quantities)
        == len(preview.entry_amounts)
        and preview.effective_entries
    ):
        raise ManualGateSenderError("entry_plan_shape_mismatch")
    if envelope.market is MarketType.SPOT:
        if (
            preview.venue_quantity_unit is not VenueQuantityUnit.BASE_ASSET
            or preview.futures_execution_terms is not None
            or preview.venue_entry_quantities
            != preview.economic_base_entry_quantities
        ):
            raise ManualGateSenderError("spot_quantity_binding_mismatch")
    else:
        terms = preview.futures_execution_terms
        if (
            preview.venue_quantity_unit is not VenueQuantityUnit.CONTRACT
            or terms is None
            or preview.venue_quantity_quantum != terms.contract_quantum
            or preview.economic_base_entry_quantities
            != tuple(
                quantity * terms.quanto_multiplier
                for quantity in preview.venue_entry_quantities
            )
        ):
            raise ManualGateSenderError("futures_quantity_binding_mismatch")
    side = OrderSide.BUY if preview.direction is PositionDirection.LONG else OrderSide.SELL
    fee_allocations = _split_decimal(preview.estimated_fee, len(preview.effective_entries))
    registry = LogicalSubmissionRegistry()
    legs: list[ManualGateLeg] = []
    for index, (price, quantity, fee_quote) in enumerate(
        zip(
            preview.effective_entries,
            preview.venue_entry_quantities,
            fee_allocations,
            strict=True,
        )
    ):
        identity = registry.register(
            LogicalSubmission(
                environment=Environment.TESTNET,
                hashed_subaccount=envelope.hashed_account,
                intent_id=envelope.intent_id,
                leg_type=OrderLegType.ENTRY,
                leg_index=index,
                protection_generation=None,
                exit_attempt_sequence=None,
                action=SubmissionAction.CREATE,
                side=side,
                quantized_price=price,
                quantized_quantity=quantity,
            )
        )
        if envelope.market is MarketType.SPOT:
            gross_quote = quantity * price
            spot = SpotOrder(
                symbol=envelope.symbol,
                side=side.value,
                amount=quantity,
                price=price,
                gross_quote=gross_quote,
                fee_quote=fee_quote,
                all_in_quote=gross_quote + fee_quote,
            )
            legs.append(
                ManualGateLeg(
                    index,
                    identity,
                    spot,
                    None,
                    VenueQuantityUnit.BASE_ASSET,
                    Decimal(1),
                )
            )
        else:
            signed_quantity = quantity if side is OrderSide.BUY else -quantity
            futures = FuturesOrder(
                contract=envelope.symbol,
                size=signed_quantity,
                price=price,
                text=identity.client_text,
                tif="gtc",
                reduce_only=False,
                close=False,
            )
            if preview.futures_execution_terms is None:
                raise ManualGateSenderError("futures_quantity_binding_mismatch")
            legs.append(
                ManualGateLeg(
                    index,
                    identity,
                    None,
                    futures,
                    VenueQuantityUnit.CONTRACT,
                    preview.futures_execution_terms.quanto_multiplier,
                )
            )
    canonical = _plan_bytes(envelope, tuple(legs))
    return VerifiedManualGatePlan(
        payload_ref=envelope.payload_ref,
        intent_id=envelope.intent_id,
        envelope_fingerprint=envelope.fingerprint,
        plan_hash=_sha(canonical),
        legs=tuple(legs),
    )


class ManualGateSender:
    """Load, rebind, submit, and read-only reconcile a durable manual plan."""

    __slots__ = ("_client", "_payload_store")

    def __init__(self, *, payload_store: ManualPayloadStore, client: GateRestClient) -> None:
        self._payload_store = payload_store
        self._client = client

    async def send(
        self,
        message: OutboxMessage,
        *,
        payload_fingerprint: str | None,
        capability: OrderAuthorityCapability,
    ) -> SendResult:
        """Perform exactly one persisted logical-leg write under its UNKNOWN fence."""
        require_order_authority(capability)
        leg = await self._load_leg(message, payload_fingerprint=payload_fingerprint)
        _request_started_at(message)
        expiry_ms = _request_expiry_ms(message)
        try:
            result = await self._create_leg(
                leg,
                capability=capability,
                request_expiry_ms=expiry_ms,
            )
            return _send_result(_gate_order_result(message, leg, result))
        except GateDefinitiveRejectionError:
            return _rejection_result(message, leg, GateVenueState.HTTP_REJECTED)
        except GateSigningError:
            return _rejection_result(message, leg, GateVenueState.SIGNING_REJECTED)
        except (
            GateApiError,
            GateContractError,
            GateOrderResultError,
            OSError,
            TimeoutError,
        ):
            raise TimeoutError("manual_gate_outcome_unknown") from None

    async def reconcile(self, message: OutboxMessage) -> tuple[SendResult, ...]:
        """Resolve a restart only by reads; never issue a replacement POST."""
        leg = await self._load_leg(message, payload_fingerprint=None)
        sent_at = _request_started_at(message)
        expiry_ms = _request_expiry_ms(message)
        try:
            result: SpotOrderSubmission | FuturesOrderSubmission
            if leg.spot_order is not None:
                result = await self._client.reconcile_spot_order(
                    leg.spot_order,
                    identity=leg.identity,
                    sent_at=sent_at,
                    request_expiry_ms=expiry_ms,
                )
            else:
                if leg.futures_order is None:
                    raise ManualGateSenderError("single_gate_order_dto_required")
                result = await self._client.reconcile_futures_order(
                    leg.futures_order,
                    identity=leg.identity,
                    sent_at=sent_at,
                    request_expiry_ms=expiry_ms,
                )
            receipt = _send_result(_gate_order_result(message, leg, result))
        except GateApiError, GateContractError, GateOrderResultError, OSError, TimeoutError:
            return ()
        return (receipt,)

    async def _load_leg(
        self,
        message: OutboxMessage,
        *,
        payload_fingerprint: str | None,
    ) -> ManualGateLeg:
        if not isinstance(message, OutboxMessage) or message.kind is not OutboxKind.GATE_ORDER:
            raise ManualGateSenderError("manual_gate_outbox_required")
        try:
            envelope = await self._payload_store.get(message.payload_ref)
        except Exception:
            raise ManualGateSenderError("manual_gate_payload_unavailable") from None
        if envelope is None:
            raise ManualGateSenderError("manual_gate_payload_not_found")
        plan = build_manual_gate_plan(envelope)
        if (
            plan.payload_ref != message.payload_ref
            or plan.intent_id != message.intent_id
            or (
                payload_fingerprint is not None and plan.envelope_fingerprint != payload_fingerprint
            )
        ):
            raise ManualGateSenderError("manual_gate_payload_mismatch")
        sequence = message.submission_sequence
        if sequence >= len(plan.legs):
            raise ManualGateSenderError("manual_gate_submission_sequence_mismatch")
        leg = plan.legs[sequence]
        if (
            leg.index != sequence
            or leg.identity.submission.leg_index != sequence
            or message.exchange_order_id != manual_exchange_order_id(leg.identity)
        ):
            raise ManualGateSenderError("manual_gate_exchange_order_mismatch")
        return leg

    async def _create_leg(
        self,
        leg: ManualGateLeg,
        *,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> SpotOrderSubmission | FuturesOrderSubmission:
        if leg.spot_order is not None:
            return await self._client.create_spot_order(
                leg.spot_order,
                identity=leg.identity,
                capability=capability,
                request_expiry_ms=request_expiry_ms,
            )
        if leg.futures_order is None:
            raise ManualGateSenderError("single_gate_order_dto_required")
        return await self._client.create_futures_order(
            leg.futures_order,
            identity=leg.identity,
            capability=capability,
            request_expiry_ms=request_expiry_ms,
        )


def _request_expiry_ms(message: OutboxMessage) -> int:
    expiry = message.fixed_request_expiry
    if expiry is None:
        raise ManualGateSenderError("fixed_request_expiry_required")
    value = ensure_utc(expiry)
    started = _request_started_at(message)
    if value <= started:
        raise ManualGateSenderError("request_expiry_after_start_required")
    return int(value.timestamp()) * 1_000 + value.microsecond // 1_000


def _request_started_at(message: OutboxMessage) -> datetime:
    started = message.request_started_at
    if started is None:
        raise ManualGateSenderError("request_started_at_required")
    return ensure_utc(started)


def _send_result(result: GateOrderResult) -> SendResult:
    return SendResult(external_reference=result.result_hash, gate_order_result=result)


def _rejection_result(
    message: OutboxMessage,
    leg: ManualGateLeg,
    state: GateVenueState,
) -> SendResult:
    result = GateOrderResult.build(
        exchange_order_id=_bound_exchange_order_id(message, leg),
        client_text=leg.identity.client_text,
        logical_submission_hash=leg.identity.full_hash,
        gate_order_id=None,
        venue_state=state,
        requested_quantity=leg.identity.submission.quantized_quantity,
        cumulative_fill=Decimal(0),
        order_left=leg.identity.submission.quantized_quantity,
        quantity_unit=leg.quantity_unit,
        quanto_multiplier=leg.quanto_multiplier,
        fills=(),
        costs=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )
    return _send_result(result)


def _gate_order_result(
    message: OutboxMessage,
    leg: ManualGateLeg,
    submission: SpotOrderSubmission | FuturesOrderSubmission,
) -> GateOrderResult:
    if submission.outcome is GateSubmissionOutcome.READ_UNAVAILABLE:
        raise TimeoutError("manual_gate_read_unavailable")
    if (
        submission.outcome is GateSubmissionOutcome.SUBMISSION_UNKNOWN
        and submission.state
        in {
            SpotOrderReconciliationState.AMBIGUOUS,
            FuturesOrderReconciliationState.AMBIGUOUS,
        }
    ):
        raise TimeoutError("manual_gate_outcome_unknown")
    exchange_order_id = _bound_exchange_order_id(message, leg)
    requested_quantity = leg.identity.submission.quantized_quantity
    if isinstance(submission, SpotOrderSubmission):
        venue_state, gate_id, left, fills, finish_as = _spot_result_fields(
            submission,
            leg,
            requested_quantity,
        )
        costs = _spot_costs(submission)
    elif isinstance(submission, FuturesOrderSubmission):
        venue_state, gate_id, left, fills, finish_as = _futures_result_fields(
            submission,
            leg,
            requested_quantity,
        )
        costs = _futures_costs(submission)
    else:
        raise GateOrderResultError("gate_order_submission_required")
    cumulative_fill = sum((fill.quantity for fill in fills), start=Decimal(0))
    disposition = (
        GateOrderDisposition.REJECTED
        if venue_state in {GateVenueState.FAILED, VenueOrderState.FAILED}
        and cumulative_fill.is_zero()
        else GateOrderDisposition.ACCEPTED
    )
    return GateOrderResult.build(
        exchange_order_id=exchange_order_id,
        client_text=leg.identity.client_text,
        logical_submission_hash=leg.identity.full_hash,
        gate_order_id=gate_id,
        venue_state=venue_state,
        requested_venue_quantity=requested_quantity,
        cumulative_venue_fill=cumulative_fill,
        order_left_venue_quantity=left,
        quantity_unit=leg.quantity_unit,
        quanto_multiplier=leg.quanto_multiplier,
        fills=fills,
        costs=costs,
        finish_as=finish_as,
        disposition=disposition,
    )


def _spot_result_fields(
    result: SpotOrderSubmission,
    leg: ManualGateLeg,
    requested: Decimal,
) -> tuple[VenueOrderState, str, Decimal, tuple[NormalizedGateFill, ...], str | None]:
    if result.state is SpotOrderReconciliationState.AMBIGUOUS:
        raise TimeoutError("manual_gate_outcome_unknown")
    gate_id = _required_gate_id(result.order_id)
    if result.state is SpotOrderReconciliationState.SUBMITTED:
        _require_empty_submission_evidence(
            result.fill_ids,
            result.fills,
            result.order_amount,
            result.order_left,
            result.filled_base,
            result.filled_quote,
            result.status,
        )
        return VenueOrderState.SUBMISSION_UNKNOWN, gate_id, requested, (), None
    if leg.spot_order is None or result.order_amount != requested:
        raise GateOrderResultError("authoritative_spot_order_amount_required")
    if result.order_left is None or result.filled_base is None or result.filled_quote is None:
        raise GateOrderResultError("authoritative_spot_fill_totals_required")
    fills = tuple(_normalize_spot_fill(fill, gate_id, leg) for fill in result.fills)
    if result.fill_ids != tuple(fill.gate_trade_id for fill in fills):
        raise GateOrderResultError("authoritative_spot_fill_ids_required")
    cumulative = sum((fill.quantity for fill in fills), start=Decimal(0))
    quote = sum(
        (
            raw_fill.deal
            if raw_fill.deal is not None
            else raw_fill.amount * raw_fill.price
            for raw_fill in result.fills
        ),
        start=Decimal(0),
    )
    if result.filled_base != cumulative or result.filled_quote != quote:
        raise GateOrderResultError("authoritative_spot_fill_totals_required")
    return (
        _spot_venue_state(result, cumulative),
        gate_id,
        result.order_left,
        fills,
        result.status,
    )


def _futures_result_fields(
    result: FuturesOrderSubmission,
    leg: ManualGateLeg,
    requested: Decimal,
) -> tuple[VenueOrderState, str, Decimal, tuple[NormalizedGateFill, ...], str | None]:
    if result.state is FuturesOrderReconciliationState.AMBIGUOUS:
        raise TimeoutError("manual_gate_outcome_unknown")
    gate_id = _required_gate_id(result.order_id)
    if result.state is FuturesOrderReconciliationState.SUBMITTED:
        _require_empty_submission_evidence(
            result.fill_ids,
            result.fills,
            result.order_size,
            result.order_left,
            result.position_size,
            result.finish_as,
        )
        return VenueOrderState.SUBMISSION_UNKNOWN, gate_id, requested, (), None
    if result.order_size is None or abs(result.order_size) != requested:
        raise GateOrderResultError("authoritative_futures_order_size_required")
    if result.order_left is None:
        raise GateOrderResultError("authoritative_futures_order_left_required")
    fills = tuple(_normalize_futures_fill(fill, gate_id, leg) for fill in result.fills)
    if result.fill_ids != tuple(fill.gate_trade_id for fill in fills):
        raise GateOrderResultError("authoritative_futures_fill_ids_required")
    return (
        _futures_venue_state(result, fills),
        gate_id,
        abs(result.order_left),
        fills,
        result.finish_as,
    )


def _normalize_spot_fill(
    fill: SpotFill,
    gate_order_id: str,
    leg: ManualGateLeg,
) -> NormalizedGateFill:
    if (
        not isinstance(fill, SpotFill)
        or fill.order_id != gate_order_id
        or leg.spot_order is None
        or fill.symbol != leg.spot_order.symbol
        or fill.side is not leg.identity.submission.side
    ):
        raise GateOrderResultError("spot_fill_identity_mismatch")
    return NormalizedGateFill(
        gate_trade_id=fill.fill_id,
        quantity=fill.amount,
        price=fill.price,
        fee_amount=fill.fee,
        fee_currency=fill.fee_currency,
        event_time=fill.create_time,
        liquidity_role=fill.role,
    )


def _normalize_futures_fill(
    fill: FuturesFill,
    gate_order_id: str,
    leg: ManualGateLeg,
) -> NormalizedGateFill:
    expected_signed = Decimal(1) if leg.identity.submission.side is OrderSide.BUY else Decimal(-1)
    if (
        not isinstance(fill, FuturesFill)
        or fill.order_id != gate_order_id
        or leg.futures_order is None
        or fill.contract != leg.futures_order.contract
        or fill.size.copy_sign(expected_signed) != fill.size
    ):
        raise GateOrderResultError("futures_fill_identity_mismatch")
    return NormalizedGateFill(
        gate_trade_id=fill.fill_id,
        quantity=abs(fill.size),
        price=fill.price,
        fee_amount=fill.fee,
        fee_currency=fill.settle_currency,
        event_time=fill.create_time,
        close_quantity=fill.close_size,
        liquidity_role=fill.role,
        settle_currency=fill.settle_currency,
    )


def _spot_venue_state(
    result: SpotOrderSubmission,
    cumulative_fill: Decimal,
) -> VenueOrderState:
    if result.snapshot is not None:
        return result.snapshot.venue_state
    if result.state is SpotOrderReconciliationState.RECONCILED:
        return VenueOrderState.FILLED
    if result.state is SpotOrderReconciliationState.ORDER_OPEN:
        return (
            VenueOrderState.WORKING
            if cumulative_fill.is_zero()
            else VenueOrderState.PARTIALLY_FILLED
        )
    if result.state is SpotOrderReconciliationState.FAILED:
        if cumulative_fill.is_zero():
            return VenueOrderState.FAILED
        return (
            VenueOrderState.CANCELLED
            if result.status == "cancelled"
            else VenueOrderState.FAILED
        )
    raise GateOrderResultError("authoritative_spot_state_required")


def _futures_venue_state(
    result: FuturesOrderSubmission,
    fills: tuple[NormalizedGateFill, ...],
) -> VenueOrderState:
    if result.snapshot is not None:
        return result.snapshot.venue_state
    if result.state is FuturesOrderReconciliationState.RECONCILED:
        return VenueOrderState.FILLED
    if result.state is FuturesOrderReconciliationState.ORDER_OPEN:
        return (
            VenueOrderState.WORKING
            if not fills
            else VenueOrderState.PARTIALLY_FILLED
        )
    if result.state is not FuturesOrderReconciliationState.FAILED:
        raise GateOrderResultError("authoritative_futures_state_required")
    if result.finish_as == "filled":
        return VenueOrderState.FILLED
    if result.finish_as == "liquidated":
        return VenueOrderState.LIQUIDATED
    if result.finish_as == "auto_deleveraged":
        return VenueOrderState.AUTO_DELEVERAGED
    if result.finish_as in {
        "cancelled",
        "ioc",
        "reduce_only",
        "position_closed",
        "reduce_out",
        "stp",
    }:
        return VenueOrderState.CANCELLED
    return VenueOrderState.FAILED


def _spot_costs(result: SpotOrderSubmission) -> tuple[GateCost, ...]:
    costs: list[GateCost] = []
    for fill in result.fills:
        _append_signed_cost(
            costs,
            source_ref=f"fill:{fill.fill_id}:fee",
            amount=fill.fee,
            currency=fill.fee_currency,
        )
        _append_fee_cost(
            costs,
            source_ref=f"fill:{fill.fill_id}:point_fee",
            amount=fill.point_fee,
            currency="POINT",
        )
        _append_fee_cost(
            costs,
            source_ref=f"fill:{fill.fill_id}:gt_fee",
            amount=fill.gt_fee,
            currency="GT",
        )
    if result.rebated_fee < 0:
        raise GateOrderResultError("nonnegative_spot_order_rebate_required")
    if result.rebated_fee > 0:
        if result.order_id is None or result.rebated_fee_currency is None:
            raise GateOrderResultError("spot_order_rebate_currency_required")
        costs.append(
            GateCost(
                source_ref=f"order:{result.order_id}:rebated_fee",
                kind=GateCostKind.REBATE,
                currency=result.rebated_fee_currency,
                amount=result.rebated_fee,
            )
        )
    return tuple(costs)


def _futures_costs(result: FuturesOrderSubmission) -> tuple[GateCost, ...]:
    costs: list[GateCost] = []
    for fill in result.fills:
        _append_signed_cost(
            costs,
            source_ref=f"fill:{fill.fill_id}:fee",
            amount=fill.fee,
            currency=fill.settle_currency,
        )
        _append_fee_cost(
            costs,
            source_ref=f"fill:{fill.fill_id}:point_fee",
            amount=fill.point_fee,
            currency="POINT",
        )
    return tuple(costs)


def _append_signed_cost(
    costs: list[GateCost],
    *,
    source_ref: str,
    amount: Decimal,
    currency: str,
) -> None:
    if not isinstance(amount, Decimal) or not amount.is_finite():
        raise GateOrderResultError("finite_gate_cost_amount_required")
    if amount.is_zero():
        return
    costs.append(
        GateCost(
            source_ref=source_ref,
            kind=GateCostKind.FEE if amount > 0 else GateCostKind.REBATE,
            currency=currency,
            amount=abs(amount),
        )
    )


def _append_fee_cost(
    costs: list[GateCost],
    *,
    source_ref: str,
    amount: Decimal,
    currency: str,
) -> None:
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0:
        raise GateOrderResultError("nonnegative_gate_fee_required")
    if amount.is_zero():
        return
    costs.append(
        GateCost(
            source_ref=source_ref,
            kind=GateCostKind.FEE,
            currency=currency,
            amount=amount,
        )
    )


def _required_gate_id(value: str | None) -> str:
    if value is None:
        raise GateOrderResultError("authoritative_gate_order_id_required")
    return value


def _bound_exchange_order_id(message: OutboxMessage, leg: ManualGateLeg) -> str:
    expected = manual_exchange_order_id(leg.identity)
    if message.exchange_order_id != expected:
        raise ManualGateSenderError("manual_gate_exchange_order_mismatch")
    return expected


def _require_empty_submission_evidence(*values: object) -> None:
    if any(value not in (None, (), "") for value in values):
        raise GateOrderResultError("submitted_gate_result_must_be_unfilled")


def _require_identity(identity: LogicalSubmissionIdentity) -> None:
    if not isinstance(identity, LogicalSubmissionIdentity):
        raise ManualGateSenderError("logical_submission_identity_required")


def _plan_bytes(
    envelope: ManualPreSendEnvelope,
    legs: tuple[ManualGateLeg, ...],
) -> bytes:
    rows: list[list[str | int]] = []
    for leg in legs:
        order = leg.spot_order if leg.spot_order is not None else leg.futures_order
        if order is None:
            raise ManualGateSenderError("single_gate_order_dto_required")
        if isinstance(order, SpotOrder):
            values = [
                order.symbol,
                order.side,
                canonical_decimal_text(order.amount),
                canonical_decimal_text(order.price),
                canonical_decimal_text(order.gross_quote),
                canonical_decimal_text(order.fee_quote),
                canonical_decimal_text(order.all_in_quote),
            ]
        else:
            values = [
                order.contract,
                canonical_decimal_text(order.size),
                canonical_decimal_text(order.price),
                order.text,
                order.tif,
                str(order.reduce_only),
                str(order.close),
            ]
        rows.append(
            [
                leg.index,
                leg.identity.full_hash,
                leg.quantity_unit.value,
                canonical_decimal_text(leg.quanto_multiplier),
                *values,
            ]
        )
    return json.dumps(
        [
            "MANUAL_GATE_PLAN_V2",
            envelope.payload_ref,
            envelope.intent_id,
            envelope.fingerprint,
            rows,
        ],
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")


def _split_decimal(total: Decimal, count: int) -> tuple[Decimal, ...]:
    if count <= 0:
        raise ManualGateSenderError("positive_gate_leg_count_required")
    share = total / Decimal(count)
    values = [share for _ in range(count - 1)]
    values.append(total - sum(values, Decimal(0)))
    return tuple(values)


def _sha(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()
