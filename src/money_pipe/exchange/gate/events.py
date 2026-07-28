"""Canonical Gate WebSocket hints and authoritative REST account evidence."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import canonical_decimal_text, ensure_utc


class GateEventError(SafeDomainError):
    """Gate event or snapshot evidence is malformed."""


@dataclass(frozen=True, slots=True)
class GateWebSocketHint:
    """Latency hint only; never carries authoritative trading state."""

    channel: str
    event_ref: str
    observed_at: datetime

    def __post_init__(self) -> None:
        if (
            not isinstance(self.channel, str)
            or not self.channel
            or not isinstance(self.event_ref, str)
            or not self.event_ref
        ):
            raise GateEventError("canonical_gate_websocket_hint_required")
        try:
            ensure_utc(self.observed_at)
        except TypeError, ValueError:
            raise GateEventError("utc_gate_websocket_hint_required") from None


@dataclass(frozen=True, slots=True)
class GateOrderEvidence:
    order_id: str
    state: str
    client_text: str | None
    bot_owned: bool
    exposure_increasing: bool
    protective: bool

    def __post_init__(self) -> None:
        if not isinstance(self.order_id, str) or not self.order_id:
            raise GateEventError("gate_order_id_required")
        if self.state not in {
            "WORKING",
            "PARTIALLY_FILLED",
            "FILLED",
            "CANCELLED",
            "FAILED",
        }:
            raise GateEventError("canonical_gate_order_state_required")
        if self.client_text is not None and (
            not isinstance(self.client_text, str)
            or not self.client_text.startswith("t-h1")
            or len(self.client_text) != 30
        ):
            raise GateEventError("canonical_gate_client_text_required")
        if not all(
            isinstance(value, bool)
            for value in (self.bot_owned, self.exposure_increasing, self.protective)
        ):
            raise GateEventError("boolean_gate_order_flags_required")
        if self.protective and self.exposure_increasing:
            raise GateEventError("protective_order_cannot_increase_exposure")


@dataclass(frozen=True, slots=True)
class GateFillEvidence:
    trade_id: str
    order_id: str
    quantity: Decimal
    occurred_at: datetime

    def __post_init__(self) -> None:
        if (
            not isinstance(self.trade_id, str)
            or not self.trade_id
            or not isinstance(self.order_id, str)
            or not self.order_id
            or not isinstance(self.quantity, Decimal)
            or not self.quantity.is_finite()
            or self.quantity <= 0
        ):
            raise GateEventError("canonical_gate_fill_evidence_required")
        try:
            ensure_utc(self.occurred_at)
        except TypeError, ValueError:
            raise GateEventError("utc_gate_fill_time_required") from None


@dataclass(frozen=True, slots=True)
class GatePositionEvidence:
    contract: str
    signed_size: Decimal
    bot_owned: bool
    liquidation: bool
    adl: bool

    def __post_init__(self) -> None:
        if (
            not isinstance(self.contract, str)
            or not self.contract
            or not isinstance(self.signed_size, Decimal)
            or not self.signed_size.is_finite()
            or not all(
                isinstance(value, bool)
                for value in (self.bot_owned, self.liquidation, self.adl)
            )
        ):
            raise GateEventError("canonical_gate_position_evidence_required")


@dataclass(frozen=True, slots=True)
class GateAccountSnapshot:
    """REST-derived account truth across orders, fills, balances, and positions."""

    snapshot_ref: str
    environment: str
    hashed_account: str
    captured_at: datetime
    overlap_from: datetime
    orders: tuple[GateOrderEvidence, ...]
    fills: tuple[GateFillEvidence, ...]
    positions: tuple[GatePositionEvidence, ...]
    balances: tuple[tuple[str, Decimal], ...]

    def __post_init__(self) -> None:
        if (
            not is_canonical_sha256_reference(self.snapshot_ref)
            or self.environment not in {"TESTNET", "LIVE"}
            or not is_canonical_sha256_reference(self.hashed_account)
        ):
            raise GateEventError("canonical_gate_snapshot_ref_required")
        try:
            captured = ensure_utc(self.captured_at)
            overlap = ensure_utc(self.overlap_from)
        except TypeError, ValueError:
            raise GateEventError("utc_gate_snapshot_time_required") from None
        if overlap > captured:
            raise GateEventError("gate_snapshot_overlap_after_capture")
        if (
            not isinstance(self.orders, tuple)
            or not all(isinstance(row, GateOrderEvidence) for row in self.orders)
            or len({row.order_id for row in self.orders}) != len(self.orders)
            or not isinstance(self.fills, tuple)
            or not all(isinstance(row, GateFillEvidence) for row in self.fills)
            or len({row.trade_id for row in self.fills}) != len(self.fills)
            or not isinstance(self.positions, tuple)
            or not all(isinstance(row, GatePositionEvidence) for row in self.positions)
            or len({row.contract for row in self.positions}) != len(self.positions)
        ):
            raise GateEventError("canonical_gate_snapshot_rows_required")
        currencies: set[str] = set()
        for currency, amount in self.balances:
            if (
                not isinstance(currency, str)
                or not currency
                or currency in currencies
                or not isinstance(amount, Decimal)
                or not amount.is_finite()
                or amount < 0
            ):
                raise GateEventError("canonical_gate_balance_evidence_required")
            currencies.add(currency)
        if any(fill.occurred_at > captured for fill in self.fills):
            raise GateEventError("gate_fill_after_snapshot_capture")
        if self.snapshot_ref != _account_snapshot_ref(
            environment=self.environment,
            hashed_account=self.hashed_account,
            captured_at=self.captured_at,
            overlap_from=self.overlap_from,
            orders=self.orders,
            fills=self.fills,
            positions=self.positions,
            balances=self.balances,
        ):
            raise GateEventError("gate_account_snapshot_hash_mismatch")

    @classmethod
    def build(
        cls,
        *,
        environment: str,
        hashed_account: str,
        captured_at: datetime,
        overlap_from: datetime,
        orders: tuple[GateOrderEvidence, ...],
        fills: tuple[GateFillEvidence, ...],
        positions: tuple[GatePositionEvidence, ...],
        balances: tuple[tuple[str, Decimal], ...],
    ) -> GateAccountSnapshot:
        """Sort account evidence and derive its tamper-evident canonical hash."""
        ordered_orders = tuple(sorted(orders, key=lambda row: row.order_id))
        ordered_fills = tuple(
            sorted(fills, key=lambda row: (row.occurred_at, row.trade_id))
        )
        ordered_positions = tuple(sorted(positions, key=lambda row: row.contract))
        ordered_balances = tuple(sorted(balances, key=lambda row: row[0]))
        snapshot_ref = _account_snapshot_ref(
            environment=environment,
            hashed_account=hashed_account,
            captured_at=captured_at,
            overlap_from=overlap_from,
            orders=ordered_orders,
            fills=ordered_fills,
            positions=ordered_positions,
            balances=ordered_balances,
        )
        return cls(
            snapshot_ref=snapshot_ref,
            environment=environment,
            hashed_account=hashed_account,
            captured_at=captured_at,
            overlap_from=overlap_from,
            orders=ordered_orders,
            fills=ordered_fills,
            positions=ordered_positions,
            balances=ordered_balances,
        )


def _account_snapshot_ref(
    *,
    environment: str,
    hashed_account: str,
    captured_at: datetime,
    overlap_from: datetime,
    orders: tuple[GateOrderEvidence, ...],
    fills: tuple[GateFillEvidence, ...],
    positions: tuple[GatePositionEvidence, ...],
    balances: tuple[tuple[str, Decimal], ...],
) -> str:
    payload = [
        "GATE_ACCOUNT_SNAPSHOT_V1",
        environment,
        hashed_account,
        ensure_utc(captured_at).isoformat().replace("+00:00", "Z"),
        ensure_utc(overlap_from).isoformat().replace("+00:00", "Z"),
        [
            [
                row.order_id,
                row.state,
                row.client_text,
                row.bot_owned,
                row.exposure_increasing,
                row.protective,
            ]
            for row in orders
        ],
        [
            [
                row.trade_id,
                row.order_id,
                canonical_decimal_text(row.quantity),
                row.occurred_at.isoformat().replace("+00:00", "Z"),
            ]
            for row in fills
        ],
        [
            [
                row.contract,
                canonical_decimal_text(row.signed_size),
                row.bot_owned,
                row.liquidation,
                row.adl,
            ]
            for row in positions
        ],
        [
            [currency, canonical_decimal_text(amount)]
            for currency, amount in balances
        ],
    ]
    canonical = json.dumps(
        payload,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


__all__ = [
    "GateAccountSnapshot",
    "GateEventError",
    "GateFillEvidence",
    "GateOrderEvidence",
    "GatePositionEvidence",
    "GateWebSocketHint",
]
