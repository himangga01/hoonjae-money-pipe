"""정확한 손실 회계와 Kill Switch 발동·취소·latch 계약."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from money_pipe.risk.kill_switch import (
    BotOpenOrder,
    KillSwitch,
    KillSwitchInput,
    KillSwitchReason,
    KillSwitchState,
)

pytestmark = pytest.mark.unit

D = Decimal


def _input(**changes: object) -> KillSwitchInput:
    values: dict[str, object] = {
        "e0": D("1000"),
        "net_external_cashflow": D("100"),
        "realized_pnl": D("0"),
        "unrealized_pnl": D("0"),
        "fees": D("0"),
        "funding": D("0"),
        "cashflow_adjusted_high_water_mark": D("1000"),
        "market_data_age": timedelta(seconds=1),
        "account_data_age": timedelta(seconds=1),
        "clock_skew": timedelta(seconds=1),
        "unknown_order_age": None,
        "account_mismatch_age": None,
        "suspected_duplicate": False,
        "suspected_secret_exposure": False,
        "stop_failure": False,
        "unexpected_reverse_exposure": False,
        "liquidation": False,
        "adl": False,
        "explicit_flatten": False,
        "open_orders": (),
    }
    values.update(changes)
    return KillSwitchInput(**values)  # type: ignore[arg-type]


def test_daily_loss_uses_e0_external_cashflow_realized_unrealized_fee_and_funding() -> None:
    decision = KillSwitch().evaluate(
        _input(
            realized_pnl=D("-10"),
            unrealized_pnl=D("-5"),
            fees=D("2"),
            funding=D("-3"),
        )
    )

    assert decision.equity_now == D("1080")
    assert decision.cashflow_adjusted_equity == D("980")
    assert decision.daily_loss == D("0.02")
    assert KillSwitchReason.DAILY_LOSS in decision.reasons


def test_drawdown_triggers_at_exact_five_percent_boundary() -> None:
    decision = KillSwitch().evaluate(
        _input(
            net_external_cashflow=D("0"),
            realized_pnl=D("-50"),
            unrealized_pnl=D("0"),
            fees=D("0"),
            funding=D("0"),
            cashflow_adjusted_high_water_mark=D("1000"),
        )
    )

    assert decision.drawdown == D("0.05")
    assert KillSwitchReason.DRAWDOWN in decision.reasons


@pytest.mark.parametrize(
    ("change", "value", "reason"),
    [
        ("market_data_age", timedelta(seconds=10, microseconds=1), KillSwitchReason.STALE_DATA),
        ("account_data_age", timedelta(seconds=10, microseconds=1), KillSwitchReason.STALE_DATA),
        ("clock_skew", timedelta(seconds=5, microseconds=1), KillSwitchReason.CLOCK_SKEW),
        ("unknown_order_age", timedelta(seconds=30, microseconds=1), KillSwitchReason.UNKNOWN_ORDER),
        (
            "account_mismatch_age",
            timedelta(seconds=30, microseconds=1),
            KillSwitchReason.ACCOUNT_MISMATCH,
        ),
        ("suspected_duplicate", True, KillSwitchReason.SUSPECTED_DUPLICATE),
        ("suspected_secret_exposure", True, KillSwitchReason.SUSPECTED_SECRET_EXPOSURE),
        ("stop_failure", True, KillSwitchReason.STOP_FAILURE),
        ("liquidation", True, KillSwitchReason.LIQUIDATION),
        ("adl", True, KillSwitchReason.ADL),
    ],
)
def test_every_normative_trigger_latches_new_exposure(
    change: str,
    value: object,
    reason: KillSwitchReason,
) -> None:
    decision = KillSwitch().evaluate(_input(**{change: value}))

    assert decision.state is KillSwitchState.LATCHED
    assert reason in decision.reasons


def test_cancellation_scope_is_bot_owned_exposure_increasing_only_and_preserves_protection() -> None:
    orders = (
        BotOpenOrder("entry-owned", bot_owned=True, exposure_increasing=True, protective=False),
        BotOpenOrder("target-owned", bot_owned=True, exposure_increasing=False, protective=True),
        BotOpenOrder("stop-owned", bot_owned=True, exposure_increasing=False, protective=True),
        BotOpenOrder("external-entry", bot_owned=False, exposure_increasing=True, protective=False),
    )

    decision = KillSwitch().evaluate(
        _input(suspected_duplicate=True, open_orders=orders)
    )

    assert decision.cancel_order_ids == ("entry-owned",)
    assert decision.preserve_order_ids == (
        "external-entry",
        "stop-owned",
        "target-owned",
    )
    assert decision.emergency_flatten_required is False


@pytest.mark.parametrize(
    "change",
    [
        {"stop_failure": True},
        {"unexpected_reverse_exposure": True},
        {"suspected_secret_exposure": True},
        {"explicit_flatten": True},
    ],
)
def test_flatten_is_reserved_for_the_four_authorized_incident_classes(
    change: dict[str, object],
) -> None:
    decision = KillSwitch().evaluate(_input(**change))

    assert decision.emergency_flatten_required is True


def test_latch_does_not_auto_clear_and_incident_epoch_is_monotonic() -> None:
    switch = KillSwitch()
    first = switch.evaluate(_input(suspected_duplicate=True))
    still_latched = switch.evaluate(_input())

    assert first.incident_epoch == 1
    assert still_latched.state is KillSwitchState.LATCHED
    assert still_latched.incident_epoch == 1
    assert still_latched.reasons == (KillSwitchReason.SUSPECTED_DUPLICATE,)
