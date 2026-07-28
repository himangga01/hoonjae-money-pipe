"""OHLCV_FALLBACK_V1 이벤트 재생과 COST_STRESS_V1 테스트."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.domain.enums import OrderSide
from money_pipe.research.costs import (
    BaseCostModel,
    CostScenarioName,
    apply_cost_scenario,
    cost_stress_v1,
)
from money_pipe.research.manifest import ManifestError
from money_pipe.research.replay import (
    Bar,
    ExitReason,
    ReplayOrder,
    adverse_exit_first,
    replay_ohlcv_fallback,
)

HASH_A = f"sha256:{'a' * 64}"


def _bar(
    index: int,
    *,
    low: str,
    high: str,
    volume: str = "1000",
    tick: str = "1",
) -> Bar:
    opened_at = datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=index)
    return Bar(
        opened_at=opened_at,
        available_at=opened_at,
        open=Decimal("100"),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal("100"),
        venue_volume=Decimal(volume),
        tick_size=Decimal(tick),
        quanto_multiplier=Decimal("1"),
    )


def test_signal_order_cannot_fill_until_next_bar_and_obeys_one_percent_cap() -> None:
    order = ReplayOrder(
        order_id="entry-1",
        side=OrderSide.BUY,
        quantity=Decimal("25"),
        limit_price=Decimal("100"),
        signal_bar_index=0,
        maker=True,
    )

    result = replay_ohlcv_fallback(
        order,
        (
            _bar(0, low="90", high="110"),
            _bar(1, low="99", high="105"),
            _bar(2, low="98", high="105"),
            _bar(3, low="98", high="105"),
        ),
        base_costs=BaseCostModel.zero(),
    )

    assert [fill.bar_index for fill in result.fills] == [1, 2, 3]
    assert [fill.quantity for fill in result.fills] == [
        Decimal("10"),
        Decimal("10"),
        Decimal("5"),
    ]
    assert result.remaining_quantity == 0


def test_maker_requires_one_tick_trade_through() -> None:
    order = ReplayOrder(
        order_id="maker",
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        limit_price=Decimal("100"),
        signal_bar_index=0,
        maker=True,
    )

    result = replay_ohlcv_fallback(
        order,
        (_bar(0, low="90", high="110"), _bar(1, low="100", high="101")),
        base_costs=BaseCostModel.zero(),
    )

    assert result.fills == ()
    assert result.remaining_quantity == Decimal("1")


def test_combined_stress_applies_half_depth_once_and_cost_multipliers_once() -> None:
    scenarios = {scenario.name: scenario for scenario in cost_stress_v1()}
    stressed = apply_cost_scenario(
        BaseCostModel(
            fee_rate=Decimal("0.001"),
            slippage_rate=Decimal("0.002"),
            funding_debit_rate=Decimal("0.003"),
            funding_credit_rate=Decimal("0.004"),
        ),
        scenarios[CostScenarioName.D],
    )
    order = ReplayOrder(
        order_id="stress",
        side=OrderSide.SELL,
        quantity=Decimal("10"),
        limit_price=Decimal("100"),
        signal_bar_index=0,
        maker=True,
    )

    result = replay_ohlcv_fallback(
        order,
        tuple(_bar(index, low="90", high="102") for index in range(6)),
        base_costs=BaseCostModel.zero(),
        scenario=scenarios[CostScenarioName.D],
        source_hash=HASH_A,
        timeframe="1d",
    )

    assert stressed.fee_rate == Decimal("0.0015")
    assert stressed.slippage_rate == Decimal("0.0030")
    assert stressed.funding_debit_rate == Decimal("0.0045")
    assert stressed.funding_credit_rate == 0
    assert result.fills[0].quantity == Decimal("5")
    assert result.model_version == "OHLCV_FALLBACK_V1"
    assert result.source_hash == HASH_A
    assert result.timeframe == "1d"


def test_same_bar_stop_is_resolved_before_target_in_adverse_direction() -> None:
    bar = _bar(1, low="89", high="111")

    assert adverse_exit_first(
        bar=bar,
        side=OrderSide.BUY,
        stop_price=Decimal("90"),
        target_price=Decimal("110"),
    ) is ExitReason.STOP


@pytest.mark.parametrize(
    "bar",
    [
        Bar(
            opened_at=datetime(2025, 1, 1, tzinfo=UTC),
            available_at=datetime(2025, 1, 1, tzinfo=UTC),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            venue_volume=Decimal("0"),
            tick_size=Decimal("1"),
            quanto_multiplier=Decimal("1"),
        ),
        Bar(
            opened_at=datetime(2025, 1, 1, tzinfo=UTC),
            available_at=datetime(2025, 1, 1, tzinfo=UTC),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            venue_volume=Decimal("10"),
            tick_size=Decimal("0"),
            quanto_multiplier=Decimal("1"),
        ),
    ],
)
def test_unverifiable_volume_tick_or_multiplier_fails_closed(bar: Bar) -> None:
    order = ReplayOrder(
        order_id="invalid-metadata",
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        limit_price=Decimal("100"),
        signal_bar_index=0,
    )
    with pytest.raises(ManifestError, match="unverifiable_market_metadata"):
        replay_ohlcv_fallback(order, (bar,), base_costs=BaseCostModel.zero())
