"""MANUAL_V1 exact boundary and preview invalidation properties."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

import pytest
from hypothesis import given
from hypothesis import strategies as st

from money_pipe.control.confirmation import (
    ConfirmationBook,
    ConfirmationError,
    ConfirmationStatus,
)
from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.risk.policy import ManualRiskPolicy, RiskCode, RiskRequest, RiskSnapshot
from money_pipe.risk.preview import (
    FuturesExecutionTerms,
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
from money_pipe.risk.reservation import ReservationBook, ReservationConflictError
from money_pipe.signals.models import CurrentPriceCondition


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
        mark_price=None,
        liquidation_buffer=Decimal(0),
        trigger_basis=None,
    )
    snapshot = RiskSnapshot(Decimal(0), Decimal(0), Decimal(0), Decimal(0), 0, False)

    decision = ManualRiskPolicy().evaluate(request, snapshot)

    assert (RiskCode.PLANNED_LOSS_LIMIT in decision.codes) is (basis_points > 50)


@pytest.mark.property
@pytest.mark.parametrize(
    ("field", "ratio", "code"),
    [
        ("planned_loss", Decimal("0.005"), RiskCode.PLANNED_LOSS_LIMIT),
        ("aggregate_open_risk", Decimal("0.02"), RiskCode.AGGREGATE_RISK_LIMIT),
        ("spot_budget", Decimal("0.10"), RiskCode.SPOT_BUDGET_LIMIT),
        ("futures_margin", Decimal("0.05"), RiskCode.FUTURES_MARGIN_LIMIT),
        ("futures_notional", Decimal("0.20"), RiskCode.FUTURES_NOTIONAL_LIMIT),
    ],
)
@given(exponent=st.integers(min_value=100, max_value=300))
def test_monetary_limits_preserve_cross_exponent_units(
    field: str,
    ratio: Decimal,
    code: RiskCode,
    exponent: int,
) -> None:
    equity = Decimal(f"1e{exponent}")
    limit = equity * ratio
    perpetual = field in {"futures_margin", "futures_notional"}
    requested_loss = Decimal(1) if field in {"planned_loss", "aggregate_open_risk"} else Decimal(0)
    request = RiskRequest(
        symbol="X_USDT",
        base_asset="X",
        market=MarketType.PERPETUAL if perpetual else MarketType.SPOT,
        direction=PositionDirection.LONG,
        equity=equity,
        planned_loss=requested_loss,
        spot_budget=Decimal(1) if field == "spot_budget" else Decimal(0),
        futures_margin=Decimal(1) if perpetual else Decimal(0),
        futures_notional=Decimal(1) if perpetual else Decimal(0),
        leverage=Decimal(1),
        gap_stressed_loss=requested_loss,
        stop_price=Decimal(90),
        liquidation_price=Decimal(80) if perpetual else None,
        mark_price=Decimal(100) if perpetual else None,
        liquidation_buffer=Decimal("0.05") if perpetual else Decimal(0),
        trigger_basis="MARK_PRICE" if perpetual else None,
    )
    snapshot = RiskSnapshot(
        aggregate_open_risk=limit if field == "aggregate_open_risk" else Decimal(0),
        spot_budget=limit if field == "spot_budget" else Decimal(0),
        futures_margin=limit if field == "futures_margin" else Decimal(0),
        futures_notional=limit if field == "futures_notional" else Decimal(0),
        manual_intents=0,
        external_or_orphaned=False,
    )

    decision = ManualRiskPolicy().evaluate(request, snapshot)

    if field == "planned_loss":
        assert code not in decision.codes
        with localcontext() as context:
            context.prec = exponent + 10
            expected_remaining = limit - Decimal(1)
    else:
        assert not decision.allowed
        assert code in decision.codes
        expected_remaining = Decimal(-1)
    assert decision.remaining[field] == expected_remaining


NOW = datetime(2026, 7, 17, 3, 0, tzinfo=UTC)
DEFAULT_GAP_STRESS = Decimal("0.01")
MANUAL_LIMIT_KEYS = (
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
PROPERTY_LIMIT_UTILIZATION = tuple((key, Decimal(0)) for key in MANUAL_LIMIT_KEYS)
PROPERTY_LIMIT_REMAINING = tuple((key, Decimal(1)) for key in MANUAL_LIMIT_KEYS)


def _preview(
    direction: PositionDirection = PositionDirection.LONG,
    *,
    gap_stress_ratio: Decimal = DEFAULT_GAP_STRESS,
    current_price: Decimal | None = None,
    two_entries: bool = False,
    condition: CurrentPriceCondition = CurrentPriceCondition.QUOTED_OR_CURRENT,
) -> tuple[OrderPreview, PreviewContext]:
    context = PreviewContext(
        metadata_hash="sha256:metadata-v1",
        risk_state_hash="sha256:risk-v1",
        account_state_hash="sha256:account-v1",
    )
    if direction is PositionDirection.LONG:
        quoted_entries = (Decimal("100"), Decimal("95")) if two_entries else (Decimal("100"),)
        quote = Quote(
            current_price if current_price is not None else Decimal("100"),
            (current_price - Decimal(1)) if current_price is not None else Decimal("99"),
            NOW,
        )
    else:
        quoted_entries = (Decimal("100"), Decimal("105")) if two_entries else (Decimal("100"),)
        quote = Quote(
            (current_price + Decimal(1)) if current_price is not None else Decimal("100"),
            current_price if current_price is not None else Decimal("99"),
            NOW,
        )
    request = PreviewRequest(
        preview_id="preview-property",
        environment=TradingEnvironment.TESTNET,
        mode=TradingMode.MANUAL,
        market=MarketType.PERPETUAL,
        direction=direction,
        base_asset="X",
        symbol="X_USDT",
        masked_subaccount="bot-***-property",
        live_locked=True,
        live_epoch=1,
        risk_policy_version="MANUAL_V1",
        risk_policy_hash="sha256:risk-policy-v1",
        limit_utilization=PROPERTY_LIMIT_UTILIZATION,
        limit_remaining=PROPERTY_LIMIT_REMAINING,
        budget=Decimal("1000"),
        quantity_quantum=Decimal("0.001"),
        price_tick=Decimal("0.01"),
        quoted_entries=quoted_entries,
        targets=(Decimal("110"),) if direction is PositionDirection.LONG else (Decimal("90"),),
        stop_price=Decimal("90") if direction is PositionDirection.LONG else Decimal("110"),
        leverage=Decimal("4"),
        fee_rate=Decimal("0.001"),
        slippage_rate=Decimal("0.002"),
        current_price_condition=condition,
        quote=quote,
        context=context,
        created_at=NOW,
        futures=FuturesPreviewInputs(
            maintenance_margin_rate=Decimal("0.005"),
            liquidation_price=Decimal("80")
            if direction is PositionDirection.LONG
            else Decimal("120"),
            mark_price=Decimal("100"),
            gap_stress_ratio=gap_stress_ratio,
            liquidation_buffer=Decimal("0.05"),
            funding_rate=Decimal("0.001"),
            trigger_basis="MARK_PRICE",
        ),
        futures_execution_terms=FuturesExecutionTerms(
            symbol="X_USDT",
            metadata_hash=context.metadata_hash,
            quanto_multiplier=Decimal("1"),
            contract_quantum=Decimal("0.001"),
            contract_min=Decimal("0.001"),
            contract_max=Decimal("1000000000"),
            price_tick=Decimal("0.01"),
        ),
    )
    return build_preview(request), context


@pytest.mark.property
@given(age_micros=st.integers(min_value=0, max_value=3_000_000))
def test_confirmation_quote_age_boundary_is_exact(age_micros: int) -> None:
    original_preview, context = _preview()
    preview = replace(
        original_preview,
        created_at=NOW - timedelta(seconds=3),
        expires_at=NOW + timedelta(seconds=57),
        quote=Quote(Decimal("100"), Decimal("99"), NOW - timedelta(seconds=3)),
    )
    confirmations = ConfirmationBook(nonce_factory=lambda: "property-nonce")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:property",
    )
    current_quote = Quote(
        Decimal("100"),
        Decimal("99"),
        NOW - timedelta(microseconds=age_micros),
    )

    if age_micros <= 2_000_000:
        assert (
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=current_quote,
                current_context=context,
                now=NOW,
            ).preview_id
            == "preview-property"
        )
    else:
        with pytest.raises(ConfirmationError, match="quote_stale"):
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=current_quote,
                current_context=context,
                now=NOW,
            )


@pytest.mark.property
@given(
    direction=st.sampled_from(tuple(PositionDirection)),
    adverse_basis_points=st.integers(min_value=0, max_value=100),
)
def test_long_and_short_adverse_price_boundary_is_exact(
    direction: PositionDirection,
    adverse_basis_points: int,
) -> None:
    preview, context = _preview(direction)
    confirmations = ConfirmationBook(nonce_factory=lambda: "adverse-property")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:property",
    )
    movement = Decimal(adverse_basis_points) / Decimal(10000)
    if direction is PositionDirection.LONG:
        current_quote = Quote(Decimal("100") * (Decimal(1) + movement), Decimal("99"), NOW)
    else:
        current_quote = Quote(Decimal("100"), Decimal("99") * (Decimal(1) - movement), NOW)

    if adverse_basis_points <= 50:
        assert (
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=current_quote,
                current_context=context,
                now=NOW,
            ).status
            is ConfirmationStatus.CONSUMED
        )
    else:
        with pytest.raises(ConfirmationError, match="adverse_price"):
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=current_quote,
                current_context=context,
                now=NOW,
            )


@pytest.mark.property
@given(state_index=st.integers(min_value=0, max_value=2), suffix=st.integers(min_value=1))
def test_every_authoritative_state_hash_invalidates_confirmation(
    state_index: int,
    suffix: int,
) -> None:
    preview, context = _preview()
    fields = ("metadata_hash", "risk_state_hash", "account_state_hash")
    changed = replace(context, **{fields[state_index]: f"sha256:changed-{suffix}"})
    confirmations = ConfirmationBook(nonce_factory=lambda: "state-property")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:property",
    )

    with pytest.raises(ConfirmationError, match="context_changed"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=Quote(Decimal("100"), Decimal("99"), NOW),
            current_context=changed,
            now=NOW,
        )
    assert confirmations.status(preview.preview_id) is ConfirmationStatus.INVALIDATED


@pytest.mark.property
@given(invalid_price=st.decimals(max_value=0, allow_nan=False, allow_infinity=False))
def test_nonpositive_current_quote_always_invalidates(invalid_price: Decimal) -> None:
    preview, context = _preview()
    confirmations = ConfirmationBook(nonce_factory=lambda: "invalid-property")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:property",
    )

    with pytest.raises(ConfirmationError, match="invalid_current_quote"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=Quote(invalid_price, Decimal("99"), NOW),
            current_context=context,
            now=NOW,
        )
    assert confirmations.status(preview.preview_id) is ConfirmationStatus.INVALIDATED


@pytest.mark.property
@given(gap_basis_points=st.integers(min_value=0, max_value=5000))
def test_gap_stress_never_omits_known_cost_debits(gap_basis_points: int) -> None:
    gap_rate = Decimal(gap_basis_points) / Decimal(10000)
    preview, _ = _preview(gap_stress_ratio=gap_rate)
    raw_gap_loss = sum(
        (
            quantity * price * gap_rate
            for quantity, price in zip(
                preview.entry_quantities,
                preview.effective_entries,
                strict=True,
            )
        ),
        Decimal(0),
    )
    known_costs = preview.estimated_fee + preview.estimated_slippage + preview.estimated_funding

    assert preview.gap_stressed_loss >= raw_gap_loss + known_costs


@pytest.mark.property
@given(
    existing_risk=st.integers(min_value=0, max_value=150),
    reserved_loss=st.integers(min_value=1, max_value=25),
)
def test_reservation_totals_include_all_active_previews(
    existing_risk: int,
    reserved_loss: int,
) -> None:
    loss = Decimal(reserved_loss)
    snapshot = RiskSnapshot(
        aggregate_open_risk=Decimal(existing_risk),
        spot_budget=Decimal(0),
        futures_margin=Decimal(0),
        futures_notional=Decimal(0),
        manual_intents=0,
        external_or_orphaned=False,
        daily_loss=Decimal(0),
        drawdown=Decimal(0),
    )
    request = RiskRequest(
        symbol="A_USDT",
        base_asset="A",
        market=MarketType.SPOT,
        direction=PositionDirection.LONG,
        equity=Decimal("10000"),
        planned_loss=loss,
        spot_budget=Decimal(0),
        futures_margin=Decimal(0),
        futures_notional=Decimal(0),
        leverage=Decimal(1),
        gap_stressed_loss=loss,
        stop_price=Decimal(9),
        liquidation_price=None,
        mark_price=None,
        liquidation_buffer=Decimal(0),
        trigger_basis=None,
    )
    book = ReservationBook(ManualRiskPolicy())
    book.reserve("preview-a", request, snapshot)
    second = replace(request, symbol="B_USDT", base_asset="B")
    expected_allowed = Decimal(existing_risk) + loss + loss <= Decimal("200")

    if expected_allowed:
        assert book.reserve("preview-b", second, snapshot).preview_id == "preview-b"
    else:
        with pytest.raises(ReservationConflictError, match="AGGREGATE_RISK_LIMIT"):
            book.reserve("preview-b", second, snapshot)


@pytest.mark.property
@given(
    direction=st.sampled_from(tuple(PositionDirection)),
    offset_units=st.integers(min_value=0, max_value=1000),
)
def test_preview_liquidation_buffer_boundary_is_strict(
    direction: PositionDirection,
    offset_units: int,
) -> None:
    offset = Decimal(offset_units) / Decimal(10000)
    liquidation = Decimal("80") if direction is PositionDirection.LONG else Decimal("120")
    boundary = (
        liquidation * Decimal("1.05")
        if direction is PositionDirection.LONG
        else liquidation * Decimal("0.95")
    )
    stop = boundary + offset if direction is PositionDirection.LONG else boundary - offset
    _, context = _preview(direction)
    request_preview, _ = _preview(direction)
    execution_terms = request_preview.futures_execution_terms
    assert execution_terms is not None
    request = PreviewRequest(
        preview_id="buffer-property",
        environment=request_preview.environment,
        mode=request_preview.mode,
        market=request_preview.market,
        direction=direction,
        base_asset=request_preview.base_asset,
        symbol=request_preview.symbol,
        masked_subaccount=request_preview.masked_subaccount,
        live_locked=request_preview.live_locked,
        live_epoch=request_preview.live_epoch,
        risk_policy_version=request_preview.risk_policy_version,
        risk_policy_hash=request_preview.risk_policy_hash,
        limit_utilization=request_preview.limit_utilization,
        limit_remaining=request_preview.limit_remaining,
        budget=request_preview.budget,
        quantity_quantum=request_preview.quantity_quantum,
        price_tick=Decimal("0.0001"),
        quoted_entries=(Decimal("100"),),
        targets=(Decimal("110"),) if direction is PositionDirection.LONG else (Decimal("90"),),
        stop_price=stop,
        leverage=request_preview.leverage,
        fee_rate=Decimal("0.001"),
        slippage_rate=Decimal("0.002"),
        current_price_condition=CurrentPriceCondition.QUOTED_OR_CURRENT,
        quote=request_preview.quote,
        context=context,
        created_at=NOW,
        futures=FuturesPreviewInputs(
            maintenance_margin_rate=Decimal("0.005"),
            liquidation_price=liquidation,
            mark_price=Decimal("100"),
            gap_stress_ratio=Decimal("0.01"),
            liquidation_buffer=Decimal("0.05"),
            funding_rate=Decimal("0.001"),
            trigger_basis="MARK_PRICE",
        ),
        futures_execution_terms=replace(
            execution_terms,
            price_tick=Decimal("0.0001"),
        ),
    )

    if offset > 0:
        distance = build_preview(request).liquidation_distance
        assert distance is not None
        assert distance > 0
    else:
        with pytest.raises(PreviewError, match="liquidation_buffer"):
            build_preview(request)


@pytest.mark.property
@given(
    direction=st.sampled_from(tuple(PositionDirection)),
    current_price=st.integers(min_value=85, max_value=115),
)
def test_quoted_only_crossing_boundary_matches_directional_ladder(
    direction: PositionDirection,
    current_price: int,
) -> None:
    current = Decimal(current_price)
    crossed = (
        current <= Decimal("95") or current >= Decimal("110")
        if direction is PositionDirection.LONG
        else current >= Decimal("105") or current <= Decimal("90")
    )

    if crossed:
        with pytest.raises(PreviewError, match="current_price_crossed_ladder"):
            _preview(
                direction,
                current_price=current,
                two_entries=True,
                condition=CurrentPriceCondition.QUOTED_ONLY,
            )
    else:
        preview, _ = _preview(
            direction,
            current_price=current,
            two_entries=True,
            condition=CurrentPriceCondition.QUOTED_ONLY,
        )
        assert preview.direction is direction


@pytest.mark.property
@given(
    direction=st.sampled_from(tuple(PositionDirection)),
    mark=st.integers(min_value=100, max_value=10000),
    distance=st.integers(min_value=-10, max_value=10),
)
def test_policy_liquidation_direction_is_strict_against_mark(
    direction: PositionDirection,
    mark: int,
    distance: int,
) -> None:
    mark_price = Decimal(mark)
    liquidation_price = mark_price + Decimal(distance)
    request = RiskRequest(
        symbol="X_USDT",
        base_asset="X",
        market=MarketType.PERPETUAL,
        direction=direction,
        equity=Decimal("1000000"),
        planned_loss=Decimal(0),
        spot_budget=Decimal(0),
        futures_margin=Decimal(0),
        futures_notional=Decimal(0),
        leverage=Decimal(1),
        gap_stressed_loss=Decimal(0),
        stop_price=(liquidation_price * Decimal("1.06"))
        if direction is PositionDirection.LONG
        else (liquidation_price * Decimal("0.94")),
        liquidation_price=liquidation_price,
        mark_price=mark_price,
        liquidation_buffer=Decimal("0.05"),
        trigger_basis="MARK_PRICE",
    )
    snapshot = RiskSnapshot(Decimal(0), Decimal(0), Decimal(0), Decimal(0), 0, False)
    expected_direction = distance < 0 if direction is PositionDirection.LONG else distance > 0

    decision = ManualRiskPolicy().evaluate(request, snapshot)

    assert (RiskCode.LIQUIDATION_DIRECTION in decision.codes) is not expected_direction


@pytest.mark.property
@given(
    market=st.sampled_from(tuple(MarketType)),
    direction=st.sampled_from(tuple(PositionDirection)),
    leverage=st.integers(min_value=1, max_value=5),
    spot_budget=st.integers(min_value=0, max_value=100),
    futures_margin=st.integers(min_value=0, max_value=100),
    futures_notional=st.integers(min_value=0, max_value=500),
)
def test_policy_market_shape_is_a_closed_invariant(
    market: MarketType,
    direction: PositionDirection,
    leverage: int,
    spot_budget: int,
    futures_margin: int,
    futures_notional: int,
) -> None:
    margin = Decimal(futures_margin)
    leverage_decimal = Decimal(leverage)
    request = RiskRequest(
        symbol="X_USDT",
        base_asset="X",
        market=market,
        direction=direction,
        equity=Decimal("1000000"),
        planned_loss=Decimal(0),
        spot_budget=Decimal(spot_budget),
        futures_margin=margin,
        futures_notional=Decimal(futures_notional),
        leverage=leverage_decimal,
        gap_stressed_loss=Decimal(0),
        stop_price=Decimal("90") if direction is PositionDirection.LONG else Decimal("110"),
        liquidation_price=(Decimal("80") if direction is PositionDirection.LONG else Decimal("120"))
        if market is MarketType.PERPETUAL
        else None,
        mark_price=Decimal("100") if market is MarketType.PERPETUAL else None,
        liquidation_buffer=Decimal("0.05") if market is MarketType.PERPETUAL else Decimal(0),
        trigger_basis="MARK_PRICE" if market is MarketType.PERPETUAL else None,
    )
    valid_shape = (
        direction is PositionDirection.LONG
        and leverage == 1
        and futures_margin == 0
        and futures_notional == 0
        if market is MarketType.SPOT
        else spot_budget == 0 and Decimal(futures_notional) == margin * leverage_decimal
    )

    snapshot = RiskSnapshot(
        Decimal(0),
        Decimal(0),
        Decimal(0),
        Decimal(0),
        0,
        False,
    )
    decision = ManualRiskPolicy().evaluate(request, snapshot)

    assert (RiskCode.INVALID_REQUEST not in decision.codes) is valid_shape
