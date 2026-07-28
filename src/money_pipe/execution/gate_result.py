"""Canonical, secret-free evidence for one identity-bound Gate order result."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import canonical_decimal_text, ensure_utc

_CLIENT_TEXT = re.compile(r"t-h1[a-z2-7]{26}\Z")
_GATE_IDENTIFIER = re.compile(r"[1-9][0-9]{0,63}\Z")
_FEE_CURRENCY = re.compile(r"[A-Z0-9]{2,16}\Z")
_FINISH_AS = re.compile(r"[a-z][a-z_]{0,63}\Z")
_ERROR_LABEL = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")


class GateOrderResultError(SafeDomainError):
    """A Gate result did not provide canonical, internally consistent evidence."""


class GateSubmissionOutcome(StrEnum):
    """Phase-aware result of one POST attempt and its authoritative reads."""

    NOT_SENT = "NOT_SENT"
    POST_DEFINITIVE_REJECTION = "POST_DEFINITIVE_REJECTION"
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"
    RECONCILED_OPEN = "RECONCILED_OPEN"
    RECONCILED_PARTIAL = "RECONCILED_PARTIAL"
    RECONCILED_TERMINAL = "RECONCILED_TERMINAL"
    READ_UNAVAILABLE = "READ_UNAVAILABLE"


class VenueOrderState(StrEnum):
    """Authoritative venue order state, independent from delivery state."""

    PERSISTED = "PERSISTED"
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"
    WORKING = "WORKING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    LIQUIDATED = "LIQUIDATED"
    AUTO_DELEVERAGED = "AUTO_DELEVERAGED"


class GateOrderDisposition(StrEnum):
    """Whether Gate accepted any part of the logical order."""

    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"


class GateVenueState(StrEnum):
    """Normalized state proven by a write response or authoritative reads."""

    SUBMITTED = "SUBMITTED"
    RECONCILED = "RECONCILED"
    ORDER_OPEN = "ORDER_OPEN"
    FAILED = "FAILED"
    HTTP_REJECTED = "HTTP_REJECTED"
    SIGNING_REJECTED = "SIGNING_REJECTED"


@dataclass(frozen=True, slots=True)
class NormalizedGateFill:
    """Venue-neutral fill evidence without credentials or account identifiers."""

    gate_trade_id: str
    quantity: Decimal
    price: Decimal
    fee_amount: Decimal
    fee_currency: str
    event_time: Decimal

    def __post_init__(self) -> None:
        if (
            not isinstance(self.gate_trade_id, str)
            or _GATE_IDENTIFIER.fullmatch(self.gate_trade_id) is None
        ):
            raise GateOrderResultError("canonical_gate_trade_id_required")
        _positive_decimal(self.quantity, "positive_gate_fill_quantity_required")
        _positive_decimal(self.price, "positive_gate_fill_price_required")
        _finite_decimal(self.fee_amount, "finite_gate_fill_fee_required")
        if (
            not isinstance(self.fee_currency, str)
            or _FEE_CURRENCY.fullmatch(self.fee_currency) is None
        ):
            raise GateOrderResultError("canonical_gate_fill_fee_currency_required")
        _positive_decimal(self.event_time, "positive_gate_fill_event_time_required")


@dataclass(frozen=True, slots=True)
class GateAuthoritativeOrderSnapshot:
    """One complete authoritative REST observation bound to a stable hash."""

    gate_order_id: str
    client_text: str
    venue_state: VenueOrderState
    requested_venue_quantity: Decimal
    cumulative_venue_fill: Decimal
    left_venue_quantity: Decimal
    fills: tuple[NormalizedGateFill, ...]
    finish_as: str | None
    observed_at: datetime
    snapshot_hash: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.gate_order_id, str)
            or _GATE_IDENTIFIER.fullmatch(self.gate_order_id) is None
        ):
            raise GateOrderResultError("canonical_gate_order_id_required")
        if (
            not isinstance(self.client_text, str)
            or _CLIENT_TEXT.fullmatch(self.client_text) is None
        ):
            raise GateOrderResultError("canonical_gate_client_text_required")
        if not isinstance(self.venue_state, VenueOrderState):
            raise GateOrderResultError("venue_order_state_required")
        _positive_decimal(
            self.requested_venue_quantity,
            "positive_requested_venue_quantity_required",
        )
        _nonnegative_decimal(
            self.cumulative_venue_fill,
            "nonnegative_cumulative_venue_fill_required",
        )
        _nonnegative_decimal(
            self.left_venue_quantity,
            "nonnegative_left_venue_quantity_required",
        )
        if (
            self.cumulative_venue_fill + self.left_venue_quantity
            != self.requested_venue_quantity
        ):
            raise GateOrderResultError("authoritative_quantity_balance_required")
        if not isinstance(self.fills, tuple) or not all(
            isinstance(fill, NormalizedGateFill) for fill in self.fills
        ):
            raise GateOrderResultError("canonical_gate_fills_required")
        if (
            sum((fill.quantity for fill in self.fills), start=Decimal(0))
            != self.cumulative_venue_fill
        ):
            raise GateOrderResultError("authoritative_fill_quantity_mismatch")
        if self.finish_as is not None and (
            not isinstance(self.finish_as, str)
            or _FINISH_AS.fullmatch(self.finish_as) is None
        ):
            raise GateOrderResultError("canonical_gate_finish_as_required")
        try:
            ensure_utc(self.observed_at)
        except TypeError, ValueError:
            raise GateOrderResultError("utc_snapshot_observed_at_required") from None
        if (
            not is_canonical_sha256_reference(self.snapshot_hash)
            or self.snapshot_hash != _snapshot_hash(self)
        ):
            raise GateOrderResultError("canonical_gate_snapshot_hash_required")

    @classmethod
    def build(
        cls,
        *,
        gate_order_id: str,
        client_text: str,
        venue_state: VenueOrderState,
        requested_venue_quantity: Decimal,
        cumulative_venue_fill: Decimal,
        left_venue_quantity: Decimal,
        fills: tuple[NormalizedGateFill, ...],
        finish_as: str | None,
        observed_at: datetime,
    ) -> GateAuthoritativeOrderSnapshot:
        """Build a snapshot while deriving its tamper-evident hash."""
        draft = object.__new__(cls)
        values = {
            "gate_order_id": gate_order_id,
            "client_text": client_text,
            "venue_state": venue_state,
            "requested_venue_quantity": requested_venue_quantity,
            "cumulative_venue_fill": cumulative_venue_fill,
            "left_venue_quantity": left_venue_quantity,
            "fills": fills,
            "finish_as": finish_as,
            "observed_at": observed_at,
        }
        for name, value in values.items():
            object.__setattr__(draft, name, value)
        object.__setattr__(draft, "snapshot_hash", _snapshot_hash(draft))
        draft.__post_init__()
        return draft


@dataclass(frozen=True, slots=True, kw_only=True)
class GateOrderReadResult:
    """Canonical phase-aware outcome returned by the Gate adapter."""

    outcome: GateSubmissionOutcome = GateSubmissionOutcome.NOT_SENT
    snapshot: GateAuthoritativeOrderSnapshot | None = None
    error_label: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, GateSubmissionOutcome):
            raise GateOrderResultError("gate_submission_outcome_required")
        reconciled = {
            GateSubmissionOutcome.RECONCILED_OPEN,
            GateSubmissionOutcome.RECONCILED_PARTIAL,
            GateSubmissionOutcome.RECONCILED_TERMINAL,
        }
        if self.outcome in reconciled:
            if not isinstance(self.snapshot, GateAuthoritativeOrderSnapshot):
                raise GateOrderResultError("authoritative_gate_snapshot_required")
            expected = {
                GateSubmissionOutcome.RECONCILED_OPEN: {
                    VenueOrderState.WORKING,
                },
                GateSubmissionOutcome.RECONCILED_PARTIAL: {
                    VenueOrderState.PARTIALLY_FILLED,
                },
                GateSubmissionOutcome.RECONCILED_TERMINAL: {
                    VenueOrderState.FILLED,
                    VenueOrderState.CANCELLED,
                    VenueOrderState.FAILED,
                    VenueOrderState.LIQUIDATED,
                    VenueOrderState.AUTO_DELEVERAGED,
                },
            }
            if self.snapshot.venue_state not in expected[self.outcome]:
                raise GateOrderResultError("gate_outcome_snapshot_state_mismatch")
        elif self.snapshot is not None:
            raise GateOrderResultError("unexpected_gate_snapshot")
        if self.error_label is not None and (
            not isinstance(self.error_label, str)
            or _ERROR_LABEL.fullmatch(self.error_label) is None
        ):
            raise GateOrderResultError("canonical_gate_error_label_required")
        if self.outcome in {
            GateSubmissionOutcome.POST_DEFINITIVE_REJECTION,
            GateSubmissionOutcome.READ_UNAVAILABLE,
        } and self.error_label is None:
            raise GateOrderResultError("gate_error_label_required")


@dataclass(frozen=True, slots=True)
class GateOrderResult:
    """Canonical result for exactly one durable exchange-order identity."""

    exchange_order_id: str
    client_text: str
    logical_submission_hash: str
    gate_order_id: str | None
    venue_state: GateVenueState
    requested_quantity: Decimal
    cumulative_fill: Decimal
    order_left: Decimal
    fill_ids: tuple[str, ...]
    fills: tuple[NormalizedGateFill, ...]
    average_fill_price: Decimal | None
    finish_as: str | None
    disposition: GateOrderDisposition
    result_hash: str

    def __post_init__(self) -> None:
        _validate_exchange_order_id(self.exchange_order_id)
        if (
            not isinstance(self.client_text, str)
            or _CLIENT_TEXT.fullmatch(self.client_text) is None
        ):
            raise GateOrderResultError("canonical_gate_client_text_required")
        if not is_canonical_sha256_reference(self.logical_submission_hash):
            raise GateOrderResultError("canonical_logical_submission_hash_required")
        if self.gate_order_id is not None and (
            not isinstance(self.gate_order_id, str)
            or _GATE_IDENTIFIER.fullmatch(self.gate_order_id) is None
        ):
            raise GateOrderResultError("canonical_gate_order_id_required")
        if not isinstance(self.venue_state, GateVenueState):
            raise GateOrderResultError("gate_venue_state_required")
        _positive_decimal(self.requested_quantity, "positive_requested_quantity_required")
        _nonnegative_decimal(self.cumulative_fill, "nonnegative_cumulative_fill_required")
        _nonnegative_decimal(self.order_left, "nonnegative_order_left_required")
        if self.cumulative_fill + self.order_left != self.requested_quantity:
            raise GateOrderResultError("gate_result_quantity_balance_required")
        if not isinstance(self.fills, tuple) or not all(
            isinstance(fill, NormalizedGateFill) for fill in self.fills
        ):
            raise GateOrderResultError("canonical_gate_fills_required")
        expected_fill_ids = tuple(fill.gate_trade_id for fill in self.fills)
        if (
            not isinstance(self.fill_ids, tuple)
            or self.fill_ids != expected_fill_ids
            or len(set(self.fill_ids)) != len(self.fill_ids)
        ):
            raise GateOrderResultError("canonical_gate_fill_ids_required")
        fill_quantity = sum((fill.quantity for fill in self.fills), start=Decimal(0))
        if fill_quantity != self.cumulative_fill:
            raise GateOrderResultError("gate_fill_quantity_mismatch")
        expected_average = _average_fill_price(self.fills)
        if self.average_fill_price != expected_average:
            raise GateOrderResultError("gate_average_fill_price_mismatch")
        if self.finish_as is not None and (
            not isinstance(self.finish_as, str) or _FINISH_AS.fullmatch(self.finish_as) is None
        ):
            raise GateOrderResultError("canonical_gate_finish_as_required")
        if not isinstance(self.disposition, GateOrderDisposition):
            raise GateOrderResultError("gate_order_disposition_required")
        _validate_disposition(self)
        if not is_canonical_sha256_reference(self.result_hash) or self.result_hash != _result_hash(
            self
        ):
            raise GateOrderResultError("canonical_gate_result_hash_required")

    @classmethod
    def build(
        cls,
        *,
        exchange_order_id: str,
        client_text: str,
        logical_submission_hash: str,
        gate_order_id: str | None,
        venue_state: GateVenueState,
        requested_quantity: Decimal,
        cumulative_fill: Decimal,
        order_left: Decimal,
        fills: tuple[NormalizedGateFill, ...],
        finish_as: str | None,
        disposition: GateOrderDisposition,
    ) -> GateOrderResult:
        """Compute all derived fill fields and the canonical result hash."""
        fill_ids = tuple(fill.gate_trade_id for fill in fills)
        average_fill_price = _average_fill_price(fills)
        draft = object.__new__(cls)
        values = {
            "exchange_order_id": exchange_order_id,
            "client_text": client_text,
            "logical_submission_hash": logical_submission_hash,
            "gate_order_id": gate_order_id,
            "venue_state": venue_state,
            "requested_quantity": requested_quantity,
            "cumulative_fill": cumulative_fill,
            "order_left": order_left,
            "fill_ids": fill_ids,
            "fills": fills,
            "average_fill_price": average_fill_price,
            "finish_as": finish_as,
            "disposition": disposition,
        }
        for name, value in values.items():
            object.__setattr__(draft, name, value)
        object.__setattr__(draft, "result_hash", _result_hash(draft))
        draft.__post_init__()
        return draft


def _validate_exchange_order_id(value: str) -> None:
    try:
        parsed = UUID(value)
    except AttributeError, TypeError, ValueError:
        raise GateOrderResultError("canonical_exchange_order_id_required") from None
    if parsed.version != 5 or str(parsed) != value:
        raise GateOrderResultError("canonical_exchange_order_id_required")


def _validate_disposition(result: GateOrderResult) -> None:
    rejected_without_venue_id = {
        GateVenueState.HTTP_REJECTED,
        GateVenueState.SIGNING_REJECTED,
    }
    if result.venue_state in rejected_without_venue_id:
        if (
            result.disposition is not GateOrderDisposition.REJECTED
            or result.gate_order_id is not None
            or not result.cumulative_fill.is_zero()
            or result.finish_as is not None
        ):
            raise GateOrderResultError("definitive_local_rejection_result_required")
        return
    if result.gate_order_id is None:
        raise GateOrderResultError("accepted_gate_order_id_required")
    if result.venue_state is GateVenueState.FAILED:
        expected = (
            GateOrderDisposition.REJECTED
            if result.cumulative_fill.is_zero()
            else GateOrderDisposition.ACCEPTED
        )
        if result.disposition is not expected:
            raise GateOrderResultError("failed_gate_disposition_mismatch")
    elif result.disposition is not GateOrderDisposition.ACCEPTED:
        raise GateOrderResultError("accepted_gate_disposition_required")


def _average_fill_price(fills: tuple[NormalizedGateFill, ...]) -> Decimal | None:
    total_quantity = sum((fill.quantity for fill in fills), start=Decimal(0))
    if total_quantity.is_zero():
        return None
    total_notional = sum(
        (fill.quantity * fill.price for fill in fills),
        start=Decimal(0),
    )
    return total_notional / total_quantity


def _snapshot_hash(snapshot: GateAuthoritativeOrderSnapshot) -> str:
    ensure_utc(snapshot.observed_at)
    fill_rows = [
        [
            fill.gate_trade_id,
            canonical_decimal_text(fill.quantity),
            canonical_decimal_text(fill.price),
            canonical_decimal_text(fill.fee_amount),
            fill.fee_currency,
            canonical_decimal_text(fill.event_time),
        ]
        for fill in snapshot.fills
    ]
    payload = json.dumps(
        [
            "GATE_AUTHORITATIVE_ORDER_SNAPSHOT_V1",
            snapshot.gate_order_id,
            snapshot.client_text,
            snapshot.venue_state.value,
            canonical_decimal_text(snapshot.requested_venue_quantity),
            canonical_decimal_text(snapshot.cumulative_venue_fill),
            canonical_decimal_text(snapshot.left_venue_quantity),
            fill_rows,
            snapshot.finish_as,
            snapshot.observed_at.isoformat().replace("+00:00", "Z"),
        ],
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _result_hash(result: GateOrderResult) -> str:
    fill_rows = [
        [
            fill.gate_trade_id,
            canonical_decimal_text(fill.quantity),
            canonical_decimal_text(fill.price),
            canonical_decimal_text(fill.fee_amount),
            fill.fee_currency,
            canonical_decimal_text(fill.event_time),
        ]
        for fill in result.fills
    ]
    payload = json.dumps(
        [
            "GATE_ORDER_RESULT_V1",
            result.exchange_order_id,
            result.client_text,
            result.logical_submission_hash,
            result.gate_order_id,
            result.venue_state.value,
            canonical_decimal_text(result.requested_quantity),
            canonical_decimal_text(result.cumulative_fill),
            canonical_decimal_text(result.order_left),
            list(result.fill_ids),
            fill_rows,
            (
                None
                if result.average_fill_price is None
                else canonical_decimal_text(result.average_fill_price)
            ),
            result.finish_as,
            result.disposition.value,
        ],
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _positive_decimal(value: Decimal, code: str) -> None:
    _finite_decimal(value, code)
    if value <= 0:
        raise GateOrderResultError(code)


def _nonnegative_decimal(value: Decimal, code: str) -> None:
    _finite_decimal(value, code)
    if value < 0:
        raise GateOrderResultError(code)


def _finite_decimal(value: Decimal, code: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise GateOrderResultError(code)
