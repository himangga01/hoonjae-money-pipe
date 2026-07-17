"""MANUAL_V1 exact boundary properties."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.risk.policy import ManualRiskPolicy, RiskCode, RiskRequest, RiskSnapshot


@pytest.mark.property
@given(
    equity=st.integers(min_value=1, max_value=10**9),
    basis_points=st.integers(min_value=0, max_value=100),
)
def test_planned_loss_boundary_is_exact(equity: int, basis_points: int) -> None:
    e = Decimal(equity)
    loss = e * Decimal(basis_points) / Decimal(10000)
    request = RiskRequest(
        symbol="X_USDT",
        base_asset="X",
        market=MarketType.SPOT,
        direction=PositionDirection.LONG,
        equity=e,
        planned_loss=loss,
        spot_budget=Decimal(0),
        futures_margin=Decimal(0),
        futures_notional=Decimal(0),
        leverage=Decimal(1),
        gap_stressed_loss=loss,
        stop_price=Decimal(9),
        liquidation_price=None,
        liquidation_buffer=Decimal(0),
        trigger_basis=None,
    )
    snapshot = RiskSnapshot(Decimal(0), Decimal(0), Decimal(0), Decimal(0), 0, False)

    decision = ManualRiskPolicy().evaluate(request, snapshot)

    assert (RiskCode.PLANNED_LOSS_LIMIT in decision.codes) is (basis_points > 50)
