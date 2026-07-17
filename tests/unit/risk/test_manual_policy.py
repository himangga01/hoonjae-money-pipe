"""MANUAL_V1 hard-limit and reservation behavior."""

from decimal import Decimal

import pytest

from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.risk.policy import ManualRiskPolicy, RiskCode, RiskRequest, RiskSnapshot
from money_pipe.risk.reservation import ReservationBook, ReservationConflictError

D = Decimal


def _request(**changes: object) -> RiskRequest:
    values: dict[str, object] = {
        "symbol": "VVV_USDT",
        "base_asset": "VVV",
        "market": MarketType.PERPETUAL,
        "direction": PositionDirection.LONG,
        "equity": D("10000"),
        "planned_loss": D("49"),
        "spot_budget": D("0"),
        "futures_margin": D("490"),
        "futures_notional": D("1900"),
        "leverage": D("4"),
        "gap_stressed_loss": D("49"),
        "stop_price": D("90"),
        "liquidation_price": D("80"),
        "liquidation_buffer": D("0.05"),
        "trigger_basis": "MARK_PRICE",
    }
    values.update(changes)
    return RiskRequest(**values)  # type: ignore[arg-type]


def _snapshot(**changes: object) -> RiskSnapshot:
    values: dict[str, object] = {
        "aggregate_open_risk": D("100"),
        "spot_budget": D("0"),
        "futures_margin": D("0"),
        "futures_notional": D("0"),
        "manual_intents": 1,
        "external_or_orphaned": False,
    }
    values.update(changes)
    return RiskSnapshot(**values)  # type: ignore[arg-type]


@pytest.mark.unit
def test_manual_v1_accepts_a_request_below_every_hard_limit() -> None:
    decision = ManualRiskPolicy().evaluate(_request(), _snapshot())

    assert decision.allowed
    assert decision.codes == ()
    assert decision.utilization["planned_loss"] == D("0.0049")
    assert decision.remaining["aggregate_open_risk"] == D("51")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case_request", "snapshot", "code"),
    [
        (_request(planned_loss=D("50.01")), _snapshot(), RiskCode.PLANNED_LOSS_LIMIT),
        (_request(gap_stressed_loss=D("51")), _snapshot(), RiskCode.PLANNED_LOSS_LIMIT),
        (
            _request(),
            _snapshot(aggregate_open_risk=D("151.01")),
            RiskCode.AGGREGATE_RISK_LIMIT,
        ),
        (
            _request(
                market=MarketType.SPOT,
                spot_budget=D("1001"),
                futures_margin=D(0),
                futures_notional=D(0),
                leverage=D(1),
            ),
            _snapshot(),
            RiskCode.SPOT_BUDGET_LIMIT,
        ),
        (_request(futures_margin=D("501")), _snapshot(), RiskCode.FUTURES_MARGIN_LIMIT),
        (_request(futures_notional=D("2001")), _snapshot(), RiskCode.FUTURES_NOTIONAL_LIMIT),
        (_request(leverage=D("5.01")), _snapshot(), RiskCode.LEVERAGE_LIMIT),
        (_request(), _snapshot(manual_intents=3), RiskCode.CONCURRENT_INTENT_LIMIT),
        (_request(), _snapshot(external_or_orphaned=True), RiskCode.AUTHORITY_MISMATCH),
        (_request(trigger_basis="LAST_PRICE"), _snapshot(), RiskCode.MARK_PRICE_TRIGGER_REQUIRED),
        (_request(stop_price=D("83")), _snapshot(), RiskCode.LIQUIDATION_BUFFER),
    ],
)
def test_manual_v1_rejects_each_hard_boundary(
    case_request: RiskRequest, snapshot: RiskSnapshot, code: RiskCode
) -> None:
    decision = ManualRiskPolicy().evaluate(case_request, snapshot)

    assert not decision.allowed
    assert code in decision.codes


@pytest.mark.unit
def test_reservation_book_enforces_single_owner_and_account_wide_totals() -> None:
    book = ReservationBook(ManualRiskPolicy())
    first = book.reserve("preview-1", _request(), _snapshot())

    with pytest.raises(ReservationConflictError, match="active_owner_conflict"):
        book.reserve("preview-2", _request(), _snapshot())

    assert book.active("preview-1") == first
    book.release("preview-1")
    assert book.reserve("preview-2", _request(), _snapshot()).preview_id == "preview-2"
