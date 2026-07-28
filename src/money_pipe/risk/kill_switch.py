"""Account-wide exact-Decimal Kill Switch evaluation and durable latching."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum

from money_pipe.domain.errors import SafeDomainError


class KillSwitchError(SafeDomainError):
    """Risk evidence is incomplete, non-decimal, or contradictory."""


class KillSwitchState(StrEnum):
    RUNNING = "RUNNING"
    LATCHED = "LATCHED"


class KillSwitchReason(StrEnum):
    DAILY_LOSS = "DAILY_LOSS"
    DRAWDOWN = "DRAWDOWN"
    STALE_DATA = "STALE_DATA"
    CLOCK_SKEW = "CLOCK_SKEW"
    UNKNOWN_ORDER = "UNKNOWN_ORDER"
    ACCOUNT_MISMATCH = "ACCOUNT_MISMATCH"
    SUSPECTED_DUPLICATE = "SUSPECTED_DUPLICATE"
    SUSPECTED_SECRET_EXPOSURE = "SUSPECTED_SECRET_EXPOSURE"
    STOP_FAILURE = "STOP_FAILURE"
    UNEXPECTED_REVERSE_EXPOSURE = "UNEXPECTED_REVERSE_EXPOSURE"
    LIQUIDATION = "LIQUIDATION"
    ADL = "ADL"
    EXPLICIT_FLATTEN = "EXPLICIT_FLATTEN"


@dataclass(frozen=True, slots=True)
class BotOpenOrder:
    order_id: str
    bot_owned: bool
    exposure_increasing: bool
    protective: bool

    def __post_init__(self) -> None:
        if not isinstance(self.order_id, str) or not self.order_id:
            raise KillSwitchError("open_order_id_required")
        if not all(
            isinstance(value, bool)
            for value in (self.bot_owned, self.exposure_increasing, self.protective)
        ):
            raise KillSwitchError("boolean_open_order_flags_required")
        if self.protective and self.exposure_increasing:
            raise KillSwitchError("protective_order_cannot_increase_exposure")


@dataclass(frozen=True, slots=True)
class KillSwitchInput:
    e0: Decimal
    net_external_cashflow: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    fees: Decimal
    funding: Decimal
    cashflow_adjusted_high_water_mark: Decimal
    market_data_age: timedelta
    account_data_age: timedelta
    clock_skew: timedelta
    unknown_order_age: timedelta | None
    account_mismatch_age: timedelta | None
    suspected_duplicate: bool
    suspected_secret_exposure: bool
    stop_failure: bool
    unexpected_reverse_exposure: bool
    liquidation: bool
    adl: bool
    explicit_flatten: bool
    open_orders: tuple[BotOpenOrder, ...]

    def __post_init__(self) -> None:
        for value in (
            self.e0,
            self.net_external_cashflow,
            self.realized_pnl,
            self.unrealized_pnl,
            self.fees,
            self.funding,
            self.cashflow_adjusted_high_water_mark,
        ):
            _finite_decimal(value)
        if self.e0 <= 0 or self.cashflow_adjusted_high_water_mark <= 0 or self.fees < 0:
            raise KillSwitchError("valid_kill_switch_accounting_required")
        for value in (
            self.market_data_age,
            self.account_data_age,
            self.clock_skew,
            self.unknown_order_age,
            self.account_mismatch_age,
        ):
            if value is not None and (
                not isinstance(value, timedelta) or value < timedelta(0)
            ):
                raise KillSwitchError("nonnegative_risk_duration_required")
        if not all(
            isinstance(value, bool)
            for value in (
                self.suspected_duplicate,
                self.suspected_secret_exposure,
                self.stop_failure,
                self.unexpected_reverse_exposure,
                self.liquidation,
                self.adl,
                self.explicit_flatten,
            )
        ):
            raise KillSwitchError("boolean_kill_switch_flag_required")
        if (
            not isinstance(self.open_orders, tuple)
            or not all(isinstance(order, BotOpenOrder) for order in self.open_orders)
            or len({order.order_id for order in self.open_orders}) != len(self.open_orders)
        ):
            raise KillSwitchError("canonical_open_orders_required")


@dataclass(frozen=True, slots=True)
class KillSwitchDecision:
    state: KillSwitchState
    incident_epoch: int
    reasons: tuple[KillSwitchReason, ...]
    equity_now: Decimal
    cashflow_adjusted_equity: Decimal
    daily_loss: Decimal
    drawdown: Decimal
    cancel_order_ids: tuple[str, ...]
    preserve_order_ids: tuple[str, ...]
    emergency_flatten_required: bool


class KillSwitch:
    """Evaluate every normative trigger and retain the first incident latch."""

    DAILY_LOSS_LIMIT = Decimal("0.02")
    DRAWDOWN_LIMIT = Decimal("0.05")
    DATA_AGE_LIMIT = timedelta(seconds=10)
    CLOCK_SKEW_LIMIT = timedelta(seconds=5)
    MISMATCH_LIMIT = timedelta(seconds=30)

    __slots__ = ("_incident_epoch", "_latched_reasons")

    def __init__(self) -> None:
        self._incident_epoch = 0
        self._latched_reasons: tuple[KillSwitchReason, ...] = ()

    def evaluate(self, evidence: KillSwitchInput) -> KillSwitchDecision:
        if not isinstance(evidence, KillSwitchInput):
            raise KillSwitchError("kill_switch_input_required")
        equity_now = (
            evidence.e0
            + evidence.net_external_cashflow
            + evidence.realized_pnl
            + evidence.unrealized_pnl
            - evidence.fees
            + evidence.funding
        )
        cashflow_adjusted_equity = equity_now - evidence.net_external_cashflow
        daily_loss = max(
            Decimal(0),
            -(equity_now - evidence.e0 - evidence.net_external_cashflow) / evidence.e0,
        )
        drawdown = max(
            Decimal(0),
            (
                evidence.cashflow_adjusted_high_water_mark - cashflow_adjusted_equity
            )
            / evidence.cashflow_adjusted_high_water_mark,
        )

        current: list[KillSwitchReason] = []
        if daily_loss >= self.DAILY_LOSS_LIMIT:
            current.append(KillSwitchReason.DAILY_LOSS)
        if drawdown >= self.DRAWDOWN_LIMIT:
            current.append(KillSwitchReason.DRAWDOWN)
        if (
            evidence.market_data_age > self.DATA_AGE_LIMIT
            or evidence.account_data_age > self.DATA_AGE_LIMIT
        ):
            current.append(KillSwitchReason.STALE_DATA)
        if evidence.clock_skew > self.CLOCK_SKEW_LIMIT:
            current.append(KillSwitchReason.CLOCK_SKEW)
        if (
            evidence.unknown_order_age is not None
            and evidence.unknown_order_age > self.MISMATCH_LIMIT
        ):
            current.append(KillSwitchReason.UNKNOWN_ORDER)
        if (
            evidence.account_mismatch_age is not None
            and evidence.account_mismatch_age > self.MISMATCH_LIMIT
        ):
            current.append(KillSwitchReason.ACCOUNT_MISMATCH)
        flag_reasons = (
            (evidence.suspected_duplicate, KillSwitchReason.SUSPECTED_DUPLICATE),
            (
                evidence.suspected_secret_exposure,
                KillSwitchReason.SUSPECTED_SECRET_EXPOSURE,
            ),
            (evidence.stop_failure, KillSwitchReason.STOP_FAILURE),
            (
                evidence.unexpected_reverse_exposure,
                KillSwitchReason.UNEXPECTED_REVERSE_EXPOSURE,
            ),
            (evidence.liquidation, KillSwitchReason.LIQUIDATION),
            (evidence.adl, KillSwitchReason.ADL),
            (evidence.explicit_flatten, KillSwitchReason.EXPLICIT_FLATTEN),
        )
        current.extend(reason for enabled, reason in flag_reasons if enabled)

        if current and not self._latched_reasons:
            self._incident_epoch += 1
            self._latched_reasons = tuple(dict.fromkeys(current))
        elif current:
            self._latched_reasons = tuple(
                dict.fromkeys((*self._latched_reasons, *current))
            )
        reasons = self._latched_reasons
        state = KillSwitchState.LATCHED if reasons else KillSwitchState.RUNNING
        cancel_order_ids = tuple(
            sorted(
                order.order_id
                for order in evidence.open_orders
                if order.bot_owned and order.exposure_increasing and not order.protective
            )
        )
        preserve_order_ids = tuple(
            sorted(
                order.order_id
                for order in evidence.open_orders
                if order.order_id not in cancel_order_ids
            )
        )
        flatten_reasons = {
            KillSwitchReason.STOP_FAILURE,
            KillSwitchReason.UNEXPECTED_REVERSE_EXPOSURE,
            KillSwitchReason.SUSPECTED_SECRET_EXPOSURE,
            KillSwitchReason.EXPLICIT_FLATTEN,
        }
        return KillSwitchDecision(
            state=state,
            incident_epoch=self._incident_epoch,
            reasons=reasons,
            equity_now=equity_now,
            cashflow_adjusted_equity=cashflow_adjusted_equity,
            daily_loss=daily_loss,
            drawdown=drawdown,
            cancel_order_ids=cancel_order_ids if state is KillSwitchState.LATCHED else (),
            preserve_order_ids=preserve_order_ids,
            emergency_flatten_required=bool(flatten_reasons.intersection(reasons)),
        )


def _finite_decimal(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise KillSwitchError("finite_decimal_risk_value_required")


__all__ = [
    "BotOpenOrder",
    "KillSwitch",
    "KillSwitchDecision",
    "KillSwitchError",
    "KillSwitchInput",
    "KillSwitchReason",
    "KillSwitchState",
]
