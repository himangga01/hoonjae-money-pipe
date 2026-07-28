"""Secret-safe deterministic Telegram trade reporting contracts."""

from dataclasses import fields, replace
from decimal import Decimal

import pytest

from money_pipe.domain.enums import MarketType, OrderSide, VenueQuantityUnit
from money_pipe.execution.gate_result import (
    GateCost,
    GateCostKind,
    GateOrderDisposition,
    GateOrderResult,
    GateVenueState,
    NormalizedGateFill,
    VenueOrderState,
)
from money_pipe.reporting.preview import ReportContext, ReportingError, RiskLimitStatus
from money_pipe.reporting.trade import (
    CurrencyAmount,
    OrderReportStatus,
    ReportHealth,
    TradeReport,
    render_trade_report,
    trade_report_from_gate_result,
)
from money_pipe.risk.preview import TradingEnvironment, TradingMode

ORDER_REF = "sha256:" + "c" * 64


def report_context() -> ReportContext:
    return ReportContext(
        environment=TradingEnvironment.LIVE,
        mode=TradingMode.AUTOMATED,
        market=MarketType.PERPETUAL,
        masked_account="bot-***-9c1d",
        live_locked=False,
        live_epoch=12,
        risk_policy_epoch=15,
        risk_policy_version="AUTO_V3",
        risk_limits=(
            RiskLimitStatus(
                name="aggregate_open_risk",
                utilization=Decimal("0.012"),
                remaining=Decimal("0.008"),
            ),
        ),
    )


def trade_report() -> TradeReport:
    return TradeReport(
        context=report_context(),
        symbol="BTC_USDT",
        order_reference=ORDER_REF,
        order_status=OrderReportStatus.PARTIALLY_FILLED,
        side=OrderSide.BUY,
        order_quantity=Decimal("2.0"),
        fill_count=2,
        filled_quantity=Decimal("1.5"),
        average_fill_price=Decimal("64000.50"),
        fee=Decimal("3.20"),
        slippage=Decimal("4.10"),
        planned_loss=Decimal("45.00"),
        gap_stressed_loss=Decimal("62.50"),
        funding=Decimal("-0.80"),
        realized_pnl=Decimal("120.00"),
        unrealized_pnl=Decimal("-15.50"),
        health=ReportHealth.DEGRADED,
        latency_ms=5_001,
    )


@pytest.mark.unit
def test_trade_report_labels_orders_fills_costs_funding_pnl_health_and_delay() -> None:
    assert render_trade_report(trade_report()) == "\n".join(
        (
            "[거래 보고]",
            "환경: LIVE",
            "모드: AUTOMATED",
            "시장: PERPETUAL",
            "계정: bot-***-9c1d",
            "실거래 잠금: UNLOCKED (live_epoch=12)",
            "리스크 정책: AUTO_V3 (risk_policy_epoch=15)",
            "위험 한도:",
            "- aggregate_open_risk: 사용=0.012, 잔여=0.008",
            "종목: BTC_USDT",
            f"주문: ref={ORDER_REF}, 상태=PARTIALLY_FILLED, 방향=BUY, 수량=2",
            "체결: 건수=2, 수량=1.5, 평균가=64000.5",
            "수량 기준: 주문 venue=2, 주문 economic_base=2, 체결 venue=1.5, 체결 economic_base=1.5",
            "비용: 수수료(USDT 환산)=3.2, 불리한 슬리피지=4.1",
            "펀딩: -0.8",
            "손익: 실현=120, 미실현=-15.5",
            "손실: 계획=45, 갭 스트레스=62.5",
            "건강: DEGRADED",
            "지연: 5001ms (DELAYED)",
            "경고: 계획 손실은 보장되지 않습니다 (planned loss not guaranteed).",
        )
    )


@pytest.mark.unit
def test_latency_boundary_is_deterministic_and_only_above_five_seconds_is_delayed() -> None:
    at_boundary = render_trade_report(replace(trade_report(), latency_ms=5_000))
    above_boundary = render_trade_report(replace(trade_report(), latency_ms=5_001))

    assert "지연: 5000ms (ON_TIME)" in at_boundary
    assert "지연: 5001ms (DELAYED)" in above_boundary


@pytest.mark.unit
def test_zero_fill_uses_na_and_keeps_every_trade_report_label() -> None:
    report = replace(
        trade_report(),
        order_status=OrderReportStatus.OPEN,
        fill_count=0,
        filled_quantity=Decimal("0"),
        average_fill_price=None,
        health=ReportHealth.HEALTHY,
        latency_ms=100,
    )

    rendered = render_trade_report(report)

    assert "체결: 건수=0, 수량=0, 평균가=N/A" in rendered
    assert "펀딩:" in rendered
    assert "손익:" in rendered
    assert "건강: HEALTHY" in rendered
    assert "지연: 100ms (ON_TIME)" in rendered
    assert "planned loss not guaranteed" in rendered


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "fill_count", "filled_quantity", "average_fill_price"),
    [
        (OrderReportStatus.FILLED, 2, Decimal("1.5"), Decimal("64000.5")),
        (OrderReportStatus.FILLED, 0, Decimal("0"), None),
        (OrderReportStatus.PARTIALLY_FILLED, 0, Decimal("0"), None),
        (OrderReportStatus.PARTIALLY_FILLED, 2, Decimal("2"), Decimal("64000.5")),
        (OrderReportStatus.OPEN, 2, Decimal("1.5"), Decimal("64000.5")),
        (OrderReportStatus.PENDING, 2, Decimal("1.5"), Decimal("64000.5")),
        (OrderReportStatus.CANCELLED, 2, Decimal("2"), Decimal("64000.5")),
        (OrderReportStatus.FAILED, 2, Decimal("1.5"), Decimal("64000.5")),
        (OrderReportStatus.UNKNOWN, 2, Decimal("2"), Decimal("64000.5")),
    ],
)
def test_trade_rejects_order_status_and_fill_contradictions(
    status: OrderReportStatus,
    fill_count: int,
    filled_quantity: Decimal,
    average_fill_price: Decimal | None,
) -> None:
    with pytest.raises(ReportingError, match="order_status_fill_mismatch"):
        replace(
            trade_report(),
            order_status=status,
            fill_count=fill_count,
            filled_quantity=filled_quantity,
            average_fill_price=average_fill_price,
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "fill_count", "filled_quantity", "average_fill_price"),
    [
        (OrderReportStatus.PENDING, 0, Decimal("0"), None),
        (OrderReportStatus.OPEN, 0, Decimal("0"), None),
        (OrderReportStatus.PARTIALLY_FILLED, 2, Decimal("1.5"), Decimal("64000.5")),
        (OrderReportStatus.FILLED, 2, Decimal("2"), Decimal("64000.5")),
        (OrderReportStatus.CANCELLED, 0, Decimal("0"), None),
        (OrderReportStatus.CANCELLED, 2, Decimal("1.5"), Decimal("64000.5")),
        (OrderReportStatus.FAILED, 0, Decimal("0"), None),
        (OrderReportStatus.UNKNOWN, 0, Decimal("0"), None),
        (OrderReportStatus.UNKNOWN, 2, Decimal("1.5"), Decimal("64000.5")),
    ],
)
def test_trade_accepts_only_the_closed_order_status_fill_matrix(
    status: OrderReportStatus,
    fill_count: int,
    filled_quantity: Decimal,
    average_fill_price: Decimal | None,
) -> None:
    report = replace(
        trade_report(),
        order_status=status,
        fill_count=fill_count,
        filled_quantity=filled_quantity,
        average_fill_price=average_fill_price,
    )

    assert report.order_status is status
    assert report.filled_quantity == filled_quantity


@pytest.mark.unit
def test_unknown_order_outcome_can_never_be_reported_as_healthy() -> None:
    with pytest.raises(ReportingError, match="unknown_order_health_mismatch"):
        replace(
            trade_report(),
            order_status=OrderReportStatus.UNKNOWN,
            fill_count=0,
            filled_quantity=Decimal("0"),
            average_fill_price=None,
            health=ReportHealth.HEALTHY,
        )

    degraded = replace(
        trade_report(),
        order_status=OrderReportStatus.UNKNOWN,
        fill_count=0,
        filled_quantity=Decimal("0"),
        average_fill_price=None,
        health=ReportHealth.DEGRADED,
    )
    assert degraded.health is ReportHealth.DEGRADED


@pytest.mark.unit
def test_trade_dto_has_no_raw_text_credentials_or_telegram_identity_fields() -> None:
    field_names = {field.name for field in fields(TradeReport)}
    forbidden = {
        "original_text",
        "raw_text",
        "api_key",
        "api_secret",
        "bot_token",
        "user_id",
        "chat_id",
    }
    assert field_names.isdisjoint(forbidden)
    assert "private" not in repr(trade_report()).lower()


@pytest.mark.unit
def test_trade_rejects_runtime_enum_decimal_count_and_fill_inconsistency() -> None:
    with pytest.raises(ReportingError, match="order_status_required"):
        replace(trade_report(), order_status="FILLED")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="order_side_required"):
        replace(trade_report(), side="BUY")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="report_health_required"):
        replace(trade_report(), health="HEALTHY")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="finite_decimal_required"):
        replace(trade_report(), realized_pnl=Decimal("Infinity"))
    assert replace(trade_report(), fee=Decimal("-0.1")).fee == Decimal("-0.1")
    with pytest.raises(ReportingError, match="nonnegative_fill_count_required"):
        replace(trade_report(), fill_count=True)
    with pytest.raises(ReportingError, match="nonnegative_latency_required"):
        replace(trade_report(), latency_ms=-1)
    with pytest.raises(ReportingError, match="filled_quantity_exceeds_order"):
        replace(trade_report(), filled_quantity=Decimal("3"))


@pytest.mark.unit
def test_trade_rejects_unsafe_context_reference_and_economic_bounds() -> None:
    with pytest.raises(ReportingError, match="report_context_required"):
        replace(trade_report(), context="unsafe")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="canonical_order_reference_required"):
        replace(trade_report(), order_reference="order\nsecret")
    with pytest.raises(ReportingError, match="nonnegative_fill_count_required"):
        replace(trade_report(), fill_count=-1)
    with pytest.raises(ReportingError, match="nonnegative_latency_required"):
        replace(trade_report(), latency_ms=True)
    with pytest.raises(ReportingError, match="positive_order_quantity_required"):
        replace(trade_report(), order_quantity=Decimal("0"))
    with pytest.raises(ReportingError, match="nonnegative_filled_quantity_required"):
        replace(trade_report(), filled_quantity=Decimal("-1"))
    with pytest.raises(ReportingError, match="gap_loss_below_planned_loss"):
        replace(trade_report(), gap_stressed_loss=Decimal("44"))


@pytest.mark.unit
@pytest.mark.parametrize(
    "unsafe_reference",
    [
        "gate-order:99887766",
        "123456789:AAExampleTelegramBotTokenShape",
        "sha256:" + "A" * 64,
    ],
)
def test_trade_rejects_raw_order_identifiers_without_reflecting_them(
    unsafe_reference: str,
) -> None:
    with pytest.raises(ReportingError) as captured:
        replace(trade_report(), order_reference=unsafe_reference)

    assert captured.value.code == "canonical_order_reference_required"
    assert str(captured.value) == "canonical_order_reference_required"
    assert unsafe_reference not in repr(captured.value)


@pytest.mark.unit
def test_trade_rejects_missing_or_impossible_average_fill_price() -> None:
    with pytest.raises(ReportingError, match="average_fill_price_required"):
        replace(trade_report(), average_fill_price=None)
    with pytest.raises(ReportingError, match="average_fill_price_forbidden"):
        replace(
            trade_report(),
            fill_count=0,
            filled_quantity=Decimal("0"),
        )
    with pytest.raises(ReportingError, match="fill_count_quantity_mismatch"):
        replace(
            trade_report(),
            fill_count=0,
            filled_quantity=Decimal("1"),
            average_fill_price=None,
        )
    with pytest.raises(ReportingError, match="finite_decimal_required"):
        replace(trade_report(), average_fill_price=Decimal("NaN"))
    with pytest.raises(ReportingError, match="average_fill_price_required"):
        replace(trade_report(), average_fill_price=Decimal("0"))


@pytest.mark.unit
def test_trade_renderer_requires_exact_dto_and_returns_only_stable_error_code() -> None:
    unsafe_payload = "api-secret-never-reflect"
    with pytest.raises(ReportingError) as captured:
        render_trade_report(unsafe_payload)  # type: ignore[arg-type]

    assert captured.value.code == "trade_report_required"
    assert str(captured.value) == "trade_report_required"
    assert unsafe_payload not in repr(captured.value)


@pytest.mark.unit
def test_trade_report_is_derived_from_canonical_gate_result_evidence() -> None:
    result = GateOrderResult.build(
        exchange_order_id="7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "d" * 64,
        gate_order_id="99887766",
        venue_state=GateVenueState.RECONCILED,
        requested_quantity=Decimal("2"),
        cumulative_fill=Decimal("1.5"),
        order_left=Decimal("0.5"),
        fills=(
            NormalizedGateFill(
                gate_trade_id="1001",
                quantity=Decimal("1.5"),
                price=Decimal("64000"),
                fee_amount=Decimal("1"),
                fee_currency="USDT",
                event_time=Decimal("1700000000"),
            ),
        ),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    report = trade_report_from_gate_result(
        context=report_context(),
        symbol="BTC_USDT",
        side=OrderSide.BUY,
        result=result,
        reference_price=Decimal("63999"),
        planned_loss=Decimal("45"),
        gap_stressed_loss=Decimal("62.5"),
        funding=Decimal("0"),
        realized_pnl=Decimal("0"),
        unrealized_pnl=Decimal("0"),
        latency_ms=123,
    )

    assert report.order_reference == result.result_hash
    assert report.order_status is OrderReportStatus.PARTIALLY_FILLED
    assert report.order_quantity == result.requested_quantity
    assert report.fill_count == len(result.fills)
    assert report.filled_quantity == result.cumulative_fill
    assert report.average_fill_price == result.average_fill_price
    assert report.fee == Decimal("1")
    assert report.slippage == Decimal("1.5")
    assert report.health is ReportHealth.HEALTHY


@pytest.mark.unit
@pytest.mark.parametrize(
    ("venue_state", "expected_health"),
    [
        (GateVenueState.HTTP_REJECTED, ReportHealth.CRITICAL),
        (GateVenueState.SIGNING_REJECTED, ReportHealth.CRITICAL),
    ],
)
def test_trade_report_maps_definitive_gate_rejection_without_fabricating_open_state(
    venue_state: GateVenueState,
    expected_health: ReportHealth,
) -> None:
    result = GateOrderResult.build(
        exchange_order_id="7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "d" * 64,
        gate_order_id=None,
        venue_state=venue_state,
        requested_quantity=Decimal("2"),
        cumulative_fill=Decimal("0"),
        order_left=Decimal("2"),
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )

    report = trade_report_from_gate_result(
        context=report_context(),
        symbol="BTC_USDT",
        side=OrderSide.BUY,
        result=result,
        reference_price=Decimal("64000"),
        planned_loss=Decimal("45"),
        gap_stressed_loss=Decimal("62.5"),
        funding=Decimal("0"),
        realized_pnl=Decimal("0"),
        unrealized_pnl=Decimal("0"),
        latency_ms=123,
    )

    assert report.order_status is OrderReportStatus.FAILED
    assert report.health is expected_health
    assert report.fee == Decimal("0")
    assert report.slippage == Decimal("0")


@pytest.mark.unit
def test_gate_trade_report_converts_base_fee_to_usdt_and_preserves_rebate_sign() -> None:
    result = GateOrderResult.build(
        exchange_order_id="7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "d" * 64,
        gate_order_id="99887766",
        venue_state=GateVenueState.RECONCILED,
        requested_quantity=Decimal("1"),
        cumulative_fill=Decimal("1"),
        order_left=Decimal("0"),
        fills=(
            NormalizedGateFill(
                gate_trade_id="1001",
                quantity=Decimal("1"),
                price=Decimal("10"),
                fee_amount=Decimal("-0.01"),
                fee_currency="BTC",
                event_time=Decimal("1700000000"),
            ),
        ),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    report = trade_report_from_gate_result(
        context=report_context(),
        symbol="BTC_USDT",
        side=OrderSide.BUY,
        result=result,
        reference_price=Decimal("10"),
        planned_loss=Decimal("1"),
        gap_stressed_loss=Decimal("2"),
        funding=Decimal("0"),
        realized_pnl=Decimal("0"),
        unrealized_pnl=Decimal("0"),
        latency_ms=1,
    )

    assert report.fee == Decimal("-0.1")
    assert report.slippage == Decimal("0")


@pytest.mark.unit
def test_gate_trade_report_preserves_fee_currency_without_fabricated_usdt_conversion() -> None:
    result = GateOrderResult.build(
        exchange_order_id="7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "d" * 64,
        gate_order_id="99887766",
        venue_state=GateVenueState.RECONCILED,
        requested_quantity=Decimal("1"),
        cumulative_fill=Decimal("1"),
        order_left=Decimal("0"),
        fills=(
            NormalizedGateFill(
                gate_trade_id="1001",
                quantity=Decimal("1"),
                price=Decimal("10"),
                fee_amount=Decimal("0.01"),
                fee_currency="GT",
                event_time=Decimal("1700000000"),
            ),
        ),
        finish_as=None,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    report = trade_report_from_gate_result(
        context=report_context(),
        symbol="BTC_USDT",
        side=OrderSide.BUY,
        result=result,
        reference_price=Decimal("10"),
        planned_loss=Decimal("1"),
        gap_stressed_loss=Decimal("2"),
        funding=Decimal("0"),
        realized_pnl=Decimal("0"),
        unrealized_pnl=Decimal("0"),
        latency_ms=1,
    )

    assert report.fee_breakdown == (CurrencyAmount("GT", Decimal("0.01")),)
    assert report.fee_usdt_equivalent is None


@pytest.mark.unit
def test_perpetual_report_uses_multiplier_for_slippage() -> None:
    result = GateOrderResult.build(
        exchange_order_id="7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "d" * 64,
        gate_order_id="99887766",
        venue_state=VenueOrderState.FILLED,
        requested_venue_quantity=Decimal("1000"),
        cumulative_venue_fill=Decimal("1000"),
        order_left_venue_quantity=Decimal("0"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.0001"),
        fills=(
            NormalizedGateFill(
                gate_trade_id="1001",
                quantity=Decimal("1000"),
                price=Decimal("1002"),
                fee_amount=Decimal("0"),
                fee_currency="USDT",
                event_time=Decimal("1700000000"),
            ),
        ),
        costs=(),
        finish_as="filled",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    report = trade_report_from_gate_result(
        context=report_context(),
        symbol="BTC_USDT",
        side=OrderSide.BUY,
        result=result,
        reference_price=Decimal("1000"),
        planned_loss=Decimal("1"),
        gap_stressed_loss=Decimal("2"),
        funding=Decimal("0"),
        realized_pnl=Decimal("0"),
        unrealized_pnl=Decimal("0"),
        latency_ms=1,
    )

    assert report.order_venue_quantity == Decimal("1000")
    assert report.order_economic_base_quantity == Decimal("0.1")
    assert report.filled_venue_quantity == Decimal("1000")
    assert report.filled_economic_base_quantity == Decimal("0.1")
    assert report.slippage == Decimal("0.2")


@pytest.mark.unit
def test_gate_result_sorts_fills_by_event_time_then_trade_id() -> None:
    later = NormalizedGateFill(
        gate_trade_id="1002",
        quantity=Decimal("1"),
        price=Decimal("11"),
        fee_amount=Decimal("0"),
        fee_currency="USDT",
        event_time=Decimal("1700000001"),
    )
    earlier_b = replace(later, gate_trade_id="1003", event_time=Decimal("1700000000"))
    earlier_a = replace(later, gate_trade_id="1001", event_time=Decimal("1700000000"))

    result = GateOrderResult.build(
        exchange_order_id="7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "d" * 64,
        gate_order_id="99887766",
        venue_state=VenueOrderState.FILLED,
        requested_venue_quantity=Decimal("3"),
        cumulative_venue_fill=Decimal("3"),
        order_left_venue_quantity=Decimal("0"),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal("1"),
        fills=(later, earlier_b, earlier_a),
        costs=(),
        finish_as="filled",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    assert tuple(fill.gate_trade_id for fill in result.fills) == (
        "1001",
        "1003",
        "1002",
    )


@pytest.mark.unit
def test_report_lists_third_currency_costs_without_fabricated_usdt() -> None:
    result = GateOrderResult.build(
        exchange_order_id="7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "d" * 64,
        gate_order_id="99887766",
        venue_state=VenueOrderState.FILLED,
        requested_venue_quantity=Decimal("1"),
        cumulative_venue_fill=Decimal("1"),
        order_left_venue_quantity=Decimal("0"),
        quantity_unit=VenueQuantityUnit.BASE_ASSET,
        quanto_multiplier=Decimal("1"),
        fills=(
            NormalizedGateFill(
                gate_trade_id="1001",
                quantity=Decimal("1"),
                price=Decimal("10"),
                fee_amount=Decimal("0"),
                fee_currency="USDT",
                event_time=Decimal("1700000000"),
            ),
        ),
        costs=(
            GateCost("fill:1001:gt_fee", GateCostKind.FEE, "GT", Decimal("0.2")),
            GateCost(
                "fill:1001:point_fee",
                GateCostKind.FEE,
                "POINT",
                Decimal("3"),
            ),
            GateCost(
                "order:99887766:rebated_fee",
                GateCostKind.REBATE,
                "VVV",
                Decimal("0.05"),
            ),
        ),
        finish_as="filled",
        disposition=GateOrderDisposition.ACCEPTED,
    )

    report = trade_report_from_gate_result(
        context=report_context(),
        symbol="VVV_USDT",
        side=OrderSide.BUY,
        result=result,
        reference_price=Decimal("10"),
        planned_loss=Decimal("1"),
        gap_stressed_loss=Decimal("2"),
        funding=Decimal("0"),
        realized_pnl=Decimal("0"),
        unrealized_pnl=Decimal("0"),
        latency_ms=1,
    )

    assert report.fee_breakdown == (
        CurrencyAmount("GT", Decimal("0.2")),
        CurrencyAmount("POINT", Decimal("3")),
    )
    assert report.rebate_breakdown == (CurrencyAmount("VVV", Decimal("0.05")),)
    assert report.fee_usdt_equivalent is None
    rendered = render_trade_report(report)
    assert "GT=0.2" in rendered
    assert "POINT=3" in rendered
    assert "USDT 환산=N/A" in rendered


@pytest.mark.unit
@pytest.mark.parametrize(
    ("venue_state", "finish_as", "alert"),
    [
        (
            VenueOrderState.LIQUIDATED,
            "liquidated",
            "CRITICAL_LIQUIDATION",
        ),
        (
            VenueOrderState.AUTO_DELEVERAGED,
            "auto_deleveraged",
            "CRITICAL_ADL",
        ),
    ],
)
def test_liquidation_and_adl_render_distinct_critical_alerts(
    venue_state: VenueOrderState,
    finish_as: str,
    alert: str,
) -> None:
    result = GateOrderResult.build(
        exchange_order_id="7ec2f14b-5d11-55a5-88ef-06a1b8b34bf4",
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "d" * 64,
        gate_order_id="99887766",
        venue_state=venue_state,
        requested_venue_quantity=Decimal("2"),
        cumulative_venue_fill=Decimal("1"),
        order_left_venue_quantity=Decimal("1"),
        quantity_unit=VenueQuantityUnit.CONTRACT,
        quanto_multiplier=Decimal("0.001"),
        fills=(
            NormalizedGateFill(
                gate_trade_id="1001",
                quantity=Decimal("1"),
                price=Decimal("10"),
                fee_amount=Decimal("0"),
                fee_currency="USDT",
                event_time=Decimal("1700000000"),
            ),
        ),
        costs=(),
        finish_as=finish_as,
        disposition=GateOrderDisposition.ACCEPTED,
    )

    report = trade_report_from_gate_result(
        context=report_context(),
        symbol="BTC_USDT",
        side=OrderSide.BUY,
        result=result,
        reference_price=Decimal("10"),
        planned_loss=Decimal("1"),
        gap_stressed_loss=Decimal("2"),
        funding=Decimal("0"),
        realized_pnl=Decimal("0"),
        unrealized_pnl=Decimal("0"),
        latency_ms=1,
    )

    assert report.health.value == alert
    assert f"건강: {alert}" in render_trade_report(report)
