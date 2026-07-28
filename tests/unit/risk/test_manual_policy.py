"""MANUAL_V1 hard-limit, preview, and confirmation behavior."""

import hashlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from threading import Barrier

import pytest

from money_pipe.control.confirmation import (
    ConfirmationBook,
    ConfirmationError,
    HmacConfirmationNonceIssuer,
    ConfirmationStatus,
    ConfirmationStore,
    InMemoryConfirmationStore,
    confirmation_nonce_hash,
)
from money_pipe.domain.enums import MarketType, PositionDirection, VenueQuantityUnit
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.risk.policy import ManualRiskPolicy, RiskCode, RiskRequest, RiskSnapshot
from money_pipe.risk.preview import (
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

D = Decimal
MAX_SUPPORTED_SIGNIFICANT_DIGITS = 32


def _request(**changes: object) -> RiskRequest:
    values: dict[str, object] = {
        "symbol": "VVV_USDT",
        "base_asset": "VVV",
        "market": MarketType.PERPETUAL,
        "direction": PositionDirection.LONG,
        "equity": D("10000"),
        "planned_loss": D("49"),
        "spot_budget": D("0"),
        "futures_margin": D("475"),
        "futures_notional": D("1900"),
        "leverage": D("4"),
        "gap_stressed_loss": D("49"),
        "stop_price": D("90"),
        "liquidation_price": D("80"),
        "mark_price": D("100"),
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
        "daily_loss": D("0.01"),
        "drawdown": D("0.04"),
    }
    values.update(changes)
    return RiskSnapshot(**values)  # type: ignore[arg-type]


NOW = datetime(2026, 7, 17, 3, 0, tzinfo=UTC)
DEFAULT_ASK = D("100")
DEFAULT_BID = D("99")
MANUAL_LIMIT_UTILIZATION = (
    ("aggregate_open_risk", D("0.014")),
    ("concurrent_manual_intents", D("0.6666666666666666666666666667")),
    ("daily_loss", D("0.01")),
    ("drawdown", D("0.04")),
    ("futures_margin", D("0.025")),
    ("futures_notional", D("0.10")),
    ("leverage", D("0.8")),
    ("planned_loss", D("0.004")),
    ("spot_budget", D("0")),
)
MANUAL_LIMIT_REMAINING = (
    ("aggregate_open_risk", D("60")),
    ("concurrent_manual_intents", D("1")),
    ("daily_loss", D("0.01")),
    ("drawdown", D("0.01")),
    ("futures_margin", D("250")),
    ("futures_notional", D("1000")),
    ("leverage", D("1")),
    ("planned_loss", D("10")),
    ("spot_budget", D("1000")),
)


def _quote(
    *,
    best_ask: Decimal = DEFAULT_ASK,
    best_bid: Decimal = DEFAULT_BID,
    age: timedelta = timedelta(0),
) -> Quote:
    return Quote(best_ask=best_ask, best_bid=best_bid, captured_at=NOW - age)


def _context(**changes: str) -> PreviewContext:
    values = {
        "metadata_hash": "sha256:metadata-v1",
        "risk_state_hash": "sha256:risk-v1",
        "account_state_hash": "sha256:account-v1",
    }
    values.update(changes)
    return PreviewContext(**values)


def _preview_request(**changes: object) -> PreviewRequest:
    values: dict[str, object] = {
        "preview_id": "preview-1",
        "environment": TradingEnvironment.TESTNET,
        "mode": TradingMode.MANUAL,
        "market": MarketType.PERPETUAL,
        "direction": PositionDirection.LONG,
        "base_asset": "VVV",
        "symbol": "VVV_USDT",
        "masked_subaccount": "bot-***-7f2a",
        "live_locked": True,
        "live_epoch": 7,
        "risk_policy_version": "MANUAL_V1",
        "risk_policy_hash": "sha256:risk-policy-v1",
        "limit_utilization": MANUAL_LIMIT_UTILIZATION,
        "limit_remaining": MANUAL_LIMIT_REMAINING,
        "budget": D("1000"),
        "quantity_quantum": D("0.001"),
        "price_tick": D("0.01"),
        "quoted_entries": (D("100"), D("95")),
        "targets": (D("110"),),
        "stop_price": D("90"),
        "leverage": D("4"),
        "fee_rate": D("0.001"),
        "slippage_rate": D("0.002"),
        "current_price_condition": CurrentPriceCondition.QUOTED_OR_CURRENT,
        "quote": _quote(),
        "context": _context(),
        "created_at": NOW,
        "futures": FuturesPreviewInputs(
            maintenance_margin_rate=D("0.005"),
            liquidation_price=D("80"),
            mark_price=D("100"),
            gap_stress_ratio=D("0.15"),
            liquidation_buffer=D("0.05"),
            funding_rate=D("0.001"),
            trigger_basis="MARK_PRICE",
        ),
    }
    values.update(changes)
    if values["direction"] is PositionDirection.SHORT and "futures" not in changes:
        values["futures"] = FuturesPreviewInputs(
            maintenance_margin_rate=D("0.005"),
            liquidation_price=D("120"),
            mark_price=D("100"),
            gap_stress_ratio=D("0.15"),
            liquidation_buffer=D("0.05"),
            funding_rate=D("0.001"),
            trigger_basis="MARK_PRICE",
        )
    if (
        values["market"] is MarketType.PERPETUAL
        and "futures_execution_terms" not in changes
    ):
        context = values["context"]
        assert isinstance(context, PreviewContext)
        quantity_quantum = values["quantity_quantum"]
        price_tick = values["price_tick"]
        assert isinstance(quantity_quantum, Decimal)
        assert isinstance(price_tick, Decimal)
        values["futures_execution_terms"] = FuturesExecutionTerms(
            symbol=str(values["symbol"]),
            metadata_hash=context.metadata_hash,
            quanto_multiplier=D("1"),
            contract_quantum=quantity_quantum,
            contract_min=quantity_quantum,
            contract_max=D("1000000000"),
            price_tick=price_tick,
        )
    return PreviewRequest(**values)  # type: ignore[arg-type]


@pytest.mark.unit
def test_preview_canonical_codec_and_hmac_nonce_survive_restart() -> None:
    preview = build_preview(_preview_request())
    canonical = preview.to_canonical_bytes()
    receipt_ref = "sha256:" + "7" * 64
    issuer = HmacConfirmationNonceIssuer(b"restart-stable-secret")
    nonce = issuer.issue(
        telegram_receipt_ref=receipt_ref,
        preview_id=preview.preview_id,
    )

    assert OrderPreview.from_canonical_bytes(canonical) == preview
    assert HmacConfirmationNonceIssuer(b"restart-stable-secret").issue(
        telegram_receipt_ref=receipt_ref,
        preview_id=preview.preview_id,
    ) == nonce
    assert confirmation_nonce_hash(nonce).startswith("sha256:")
    assert nonce.encode("utf-8") not in canonical


@pytest.mark.unit
def test_manual_v1_accepts_a_request_below_every_hard_limit() -> None:
    decision = ManualRiskPolicy().evaluate(_request(), _snapshot())

    assert decision.allowed
    assert decision.codes == ()
    assert decision.utilization["planned_loss"] == D("0.0049")
    assert decision.remaining["aggregate_open_risk"] == D("51")


@pytest.mark.unit
def test_spot_budget_limit_keeps_cross_exponent_request_exact() -> None:
    request = _request(
        market=MarketType.SPOT,
        direction=PositionDirection.LONG,
        equity=D("1e100"),
        planned_loss=D(0),
        gap_stressed_loss=D(0),
        spot_budget=D(1),
        futures_margin=D(0),
        futures_notional=D(0),
        leverage=D(1),
        liquidation_price=None,
        mark_price=None,
        liquidation_buffer=D(0),
        trigger_basis=None,
    )
    snapshot = _snapshot(
        aggregate_open_risk=D(0),
        spot_budget=D("1e99"),
        manual_intents=0,
        daily_loss=D(0),
        drawdown=D(0),
    )

    decision = ManualRiskPolicy().evaluate(request, snapshot)

    assert not decision.allowed
    assert RiskCode.SPOT_BUDGET_LIMIT in decision.codes
    assert decision.remaining["spot_budget"] == D(-1)


@pytest.mark.unit
def test_manual_policy_accepts_only_canonical_spot_and_perpetual_shapes() -> None:
    valid_spot = _request(
        market=MarketType.SPOT,
        direction=PositionDirection.LONG,
        spot_budget=D("500"),
        futures_margin=D(0),
        futures_notional=D(0),
        leverage=D(1),
        liquidation_price=None,
        mark_price=None,
        liquidation_buffer=D(0),
        trigger_basis=None,
    )
    valid_perpetual = _request(
        spot_budget=D(0),
        futures_margin=D("475"),
        futures_notional=D("1900"),
        leverage=D(4),
    )

    assert ManualRiskPolicy().evaluate(valid_spot, _snapshot()).allowed
    assert ManualRiskPolicy().evaluate(valid_perpetual, _snapshot()).allowed


@pytest.mark.unit
@pytest.mark.parametrize(
    "case_request",
    [
        _request(
            market=MarketType.SPOT,
            direction=PositionDirection.SHORT,
            spot_budget=D("500"),
            futures_margin=D(0),
            futures_notional=D(0),
            leverage=D(1),
        ),
        _request(
            market=MarketType.SPOT,
            spot_budget=D("500"),
            futures_margin=D(0),
            futures_notional=D(0),
            leverage=D(2),
        ),
        _request(
            market=MarketType.SPOT,
            spot_budget=D("500"),
            futures_margin=D("1"),
            futures_notional=D(0),
            leverage=D(1),
        ),
        _request(
            market=MarketType.SPOT,
            spot_budget=D("500"),
            futures_margin=D(0),
            futures_notional=D("1"),
            leverage=D(1),
        ),
        _request(spot_budget=D("1"), futures_margin=D("475"), futures_notional=D("1900")),
        _request(spot_budget=D(0), futures_margin=D("475"), futures_notional=D("1901")),
    ],
)
def test_manual_policy_rejects_cross_market_or_inconsistent_exposure_shape(
    case_request: RiskRequest,
) -> None:
    decision = ManualRiskPolicy().evaluate(case_request, _snapshot())

    assert not decision.allowed
    assert decision.codes == (RiskCode.INVALID_REQUEST,)
    assert decision.utilization == {}
    assert decision.remaining == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("changes", "error"),
    [
        (
            {
                "market": MarketType.SPOT,
                "direction": PositionDirection.SHORT,
                "leverage": D(1),
                "futures": None,
            },
            "spot_long_only",
        ),
        (
            {"market": MarketType.SPOT, "leverage": D(2), "futures": None},
            "spot_leverage_one_required",
        ),
        (
            {"market": MarketType.SPOT, "leverage": D(1)},
            "spot_futures_inputs_forbidden",
        ),
    ],
)
def test_preview_rejects_noncanonical_spot_market_shape(
    changes: dict[str, object],
    error: str,
) -> None:
    with pytest.raises(PreviewError, match=error):
        build_preview(_preview_request(**changes))


@pytest.mark.unit
def test_manual_v1_hard_limit_math_ignores_caller_decimal_precision() -> None:
    request = _request(
        equity=D("99999"),
        planned_loss=D("499.999"),
        gap_stressed_loss=D("499.999"),
    )

    with localcontext() as context:
        context.prec = 4
        decision = ManualRiskPolicy().evaluate(request, _snapshot())

    assert not decision.allowed
    assert RiskCode.PLANNED_LOSS_LIMIT in decision.codes


@pytest.mark.unit
@pytest.mark.parametrize("extreme", [D("1e10000000"), D("1e-10000000")])
def test_policy_rejects_extreme_finite_decimal_exponents_without_raw_errors(
    extreme: Decimal,
) -> None:
    decision = ManualRiskPolicy().evaluate(_request(equity=extreme), _snapshot())

    assert not decision.allowed
    assert decision.codes == (RiskCode.INVALID_REQUEST,)
    assert decision.utilization == {}
    assert decision.remaining == {}


@pytest.mark.unit
@pytest.mark.parametrize("extreme", [D("1e10000000"), D("1e-10000000")])
def test_preview_rejects_extreme_finite_decimal_exponents_with_stable_error(
    extreme: Decimal,
) -> None:
    with pytest.raises(PreviewError) as caught:
        build_preview(_preview_request(budget=extreme))

    assert str(caught.value) == "decimal_magnitude_out_of_range"


@pytest.mark.unit
def test_policy_rejects_loss_above_exact_limit_beyond_calculation_precision() -> None:
    equity = D("99999." + "9" * 100)
    with localcontext() as context:
        context.prec = 300
        exact_limit = equity * D("0.005")
        adversarial_loss = exact_limit + D("1e-105")

    decision = ManualRiskPolicy().evaluate(
        _request(
            equity=equity,
            planned_loss=adversarial_loss,
            gap_stressed_loss=adversarial_loss,
        ),
        _snapshot(),
    )

    assert not decision.allowed
    assert set(decision.codes) & {
        RiskCode.PLANNED_LOSS_LIMIT,
        RiskCode.INVALID_REQUEST,
    }


@pytest.mark.unit
def test_preview_rejects_budget_with_excess_significant_coefficient_digits() -> None:
    oversized_budget = D("1000." + "1" * 1000)

    with pytest.raises(PreviewError) as caught:
        build_preview(_preview_request(budget=oversized_budget))

    assert str(caught.value) == "decimal_precision_out_of_range"


@pytest.mark.unit
def test_policy_significant_digit_boundary_is_exact() -> None:
    at_boundary = D("9" * MAX_SUPPORTED_SIGNIFICANT_DIGITS)
    above_boundary = D("9" * (MAX_SUPPORTED_SIGNIFICANT_DIGITS + 1))

    assert ManualRiskPolicy().evaluate(_request(equity=at_boundary), _snapshot()).allowed
    rejected = ManualRiskPolicy().evaluate(
        _request(equity=above_boundary),
        _snapshot(),
    )
    assert rejected.codes == (RiskCode.INVALID_REQUEST,)


@pytest.mark.unit
def test_preview_significant_digit_boundary_is_exact_for_negative_exponent() -> None:
    at_boundary = D("0." + "1" * MAX_SUPPORTED_SIGNIFICANT_DIGITS)
    above_boundary = D("0." + "1" * (MAX_SUPPORTED_SIGNIFICANT_DIGITS + 1))

    assert build_preview(_preview_request(fee_rate=at_boundary)).estimated_fee > 0
    with pytest.raises(PreviewError, match="decimal_precision_out_of_range"):
        build_preview(_preview_request(fee_rate=above_boundary))


@pytest.mark.unit
def test_trailing_zero_decimal_forms_share_validation_and_preview_hash() -> None:
    canonical_text = "1." + "2" * (MAX_SUPPORTED_SIGNIFICANT_DIGITS - 1)
    canonical = D(canonical_text)
    padded = D(canonical_text + "0" * 1000)

    canonical_preview = build_preview(_preview_request(budget=canonical))
    padded_preview = build_preview(_preview_request(budget=padded))

    assert canonical == padded
    assert canonical_preview.preview_hash == padded_preview.preview_hash


@pytest.mark.unit
def test_decimal_exponent_bound_is_exact_and_zero_is_representation_invariant() -> None:
    positive_boundary = D("1e10000")
    negative_boundary = D("1e-10000")
    zero_with_extreme_exponent = D("0e-10000000")

    assert (
        ManualRiskPolicy()
        .evaluate(
            _request(equity=positive_boundary),
            _snapshot(),
        )
        .allowed
    )
    assert (
        RiskCode.INVALID_REQUEST
        not in ManualRiskPolicy()
        .evaluate(
            _request(planned_loss=negative_boundary, gap_stressed_loss=negative_boundary),
            _snapshot(),
        )
        .codes
    )
    assert (
        ManualRiskPolicy()
        .evaluate(
            _request(
                planned_loss=zero_with_extreme_exponent,
                gap_stressed_loss=zero_with_extreme_exponent,
            ),
            _snapshot(),
        )
        .allowed
    )
    assert build_preview(
        _preview_request(fee_rate=zero_with_extreme_exponent)
    ).estimated_fee.is_zero()

    for rejected in (D("1e10001"), D("1e-10001")):
        assert ManualRiskPolicy().evaluate(
            _request(equity=rejected),
            _snapshot(),
        ).codes == (RiskCode.INVALID_REQUEST,)
        with pytest.raises(PreviewError, match="decimal_magnitude_out_of_range"):
            build_preview(_preview_request(fee_rate=rejected))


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
                liquidation_price=None,
                mark_price=None,
                liquidation_buffer=D(0),
                trigger_basis=None,
            ),
            _snapshot(),
            RiskCode.SPOT_BUDGET_LIMIT,
        ),
        (
            _request(futures_margin=D("501"), futures_notional=D("2004")),
            _snapshot(),
            RiskCode.FUTURES_MARGIN_LIMIT,
        ),
        (
            _request(
                futures_margin=D("400.2"),
                futures_notional=D("2001"),
                leverage=D(5),
            ),
            _snapshot(),
            RiskCode.FUTURES_NOTIONAL_LIMIT,
        ),
        (
            _request(
                futures_margin=D("380"),
                futures_notional=D("1903.8"),
                leverage=D("5.01"),
            ),
            _snapshot(),
            RiskCode.LEVERAGE_LIMIT,
        ),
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


@pytest.mark.unit
def test_preview_uses_quote_without_chasing_and_shows_futures_risk_values() -> None:
    preview = build_preview(_preview_request(quote=_quote(best_ask=D("101"))))

    assert preview.effective_entries == (D("100"), D("95"))
    assert preview.futures_margin == D("999.985")
    assert preview.futures_maintenance_margin == D("19.999700")
    assert preview.liquidation_distance == D("0.2")
    assert preview.entry_amounts == (D("2000"), D("2000"))
    assert preview.entry_quantities == (D("20"), D("21.052"))
    assert preview.target_quantities == (D("41.052"),)
    assert preview.quantity_residual_notional == D("0.06")
    assert preview.estimated_fee == D("3.999940")
    assert preview.estimated_slippage == D("7.999880")
    assert preview.estimated_funding == D("3.999940")
    assert preview.planned_loss == D("321.259760")
    assert preview.notional == D("3999.940")
    assert preview.leverage == D("4")
    assert preview.gap_stressed_loss == D("615.990760")
    assert preview.planned_loss < preview.gap_stressed_loss
    assert preview.environment is TradingEnvironment.TESTNET
    assert preview.mode is TradingMode.MANUAL
    assert preview.masked_subaccount == "bot-***-7f2a"
    assert preview.live_locked
    assert preview.live_epoch == 7
    assert preview.risk_policy_version == "MANUAL_V1"
    assert preview.risk_policy_hash == "sha256:risk-policy-v1"
    assert preview.limit_utilization == MANUAL_LIMIT_UTILIZATION
    assert preview.limit_remaining == MANUAL_LIMIT_REMAINING


@pytest.mark.unit
def test_perpetual_preview_separates_contracts_from_economic_base_quantity() -> None:
    terms = FuturesExecutionTerms(
        symbol="VVV_USDT",
        metadata_hash="sha256:metadata-v1",
        quanto_multiplier=D("0.0001"),
        contract_quantum=D("1"),
        contract_min=D("1"),
        contract_max=D("100000"),
        price_tick=D("0.1"),
    )
    preview = build_preview(
        _preview_request(
            budget=D("100"),
            leverage=D("1"),
            quantity_quantum=D("1"),
            price_tick=D("0.1"),
            quoted_entries=(D("1000"),),
            targets=(D("1100"),),
            stop_price=D("900"),
            quote=_quote(best_ask=D("1000"), best_bid=D("999")),
            current_price_condition=CurrentPriceCondition.QUOTED_ONLY,
            context=_context(metadata_hash=terms.metadata_hash),
            futures_execution_terms=terms,
            futures=FuturesPreviewInputs(
                maintenance_margin_rate=D("0.005"),
                liquidation_price=D("800"),
                mark_price=D("1000"),
                gap_stress_ratio=D("0.15"),
                liquidation_buffer=D("0.05"),
                funding_rate=D("0.001"),
                trigger_basis="MARK_PRICE",
            ),
        )
    )

    assert preview.venue_quantity_unit is VenueQuantityUnit.CONTRACT
    assert preview.venue_entry_quantities == (D("1000"),)
    assert preview.economic_base_entry_quantities == (D("0.1"),)
    assert preview.entry_quantities == preview.economic_base_entry_quantities
    assert preview.venue_target_quantities == (D("1000"),)
    assert preview.economic_base_target_quantities == (D("0.1"),)
    assert preview.notional == D("100")
    assert preview.quantity_residual_notional == D("0")


@pytest.mark.unit
def test_spot_preview_keeps_base_as_venue_and_economic_quantity() -> None:
    preview = build_preview(
        _preview_request(
            market=MarketType.SPOT,
            leverage=D("1"),
            futures=None,
        )
    )

    assert preview.venue_quantity_unit is VenueQuantityUnit.BASE_ASSET
    assert preview.venue_quantity_quantum == D("0.001")
    assert preview.venue_entry_quantities == (D("5"), D("5.263"))
    assert (
        preview.venue_entry_quantities
        == preview.economic_base_entry_quantities
        == preview.entry_quantities
    )
    assert (
        preview.venue_target_quantities
        == preview.economic_base_target_quantities
        == preview.target_quantities
    )
    assert preview.futures_execution_terms is None


@pytest.mark.unit
def test_perpetual_preview_rejects_missing_execution_terms() -> None:
    with pytest.raises(PreviewError, match="futures_execution_terms_required"):
        build_preview(_preview_request(futures_execution_terms=None))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("symbol", "OTHER_USDT"),
        ("metadata_hash", "sha256:other-metadata"),
        ("contract_quantum", D("0.1")),
        ("price_tick", D("1")),
    ],
)
def test_perpetual_preview_rejects_execution_terms_drift(
    field: str,
    value: object,
) -> None:
    terms = FuturesExecutionTerms(
        symbol="VVV_USDT",
        metadata_hash="sha256:metadata-v1",
        quanto_multiplier=D("0.0001"),
        contract_quantum=D("1"),
        contract_min=D("1"),
        contract_max=D("100000"),
        price_tick=D("0.01"),
    )

    with pytest.raises(PreviewError, match="futures_execution_terms_mismatch"):
        build_preview(
            _preview_request(
                futures_execution_terms=replace(terms, **{field: value}),
            )
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("direction", "quoted", "quote", "expected"),
    [
        (
            PositionDirection.LONG,
            D("100"),
            _quote(best_ask=D("98"), best_bid=D("97")),
            D("98"),
        ),
        (
            PositionDirection.SHORT,
            D("100"),
            _quote(best_ask=D("103"), best_bid=D("102")),
            D("102"),
        ),
    ],
)
def test_quoted_or_current_uses_only_a_non_chasing_effective_price(
    direction: PositionDirection,
    quoted: Decimal,
    quote: Quote,
    expected: Decimal,
) -> None:
    request = _preview_request(
        direction=direction,
        quoted_entries=(quoted,),
        targets=(D("110"),) if direction is PositionDirection.LONG else (D("90"),),
        stop_price=D("90") if direction is PositionDirection.LONG else D("110"),
        quote=quote,
        futures=FuturesPreviewInputs(
            maintenance_margin_rate=D("0.005"),
            liquidation_price=D("80") if direction is PositionDirection.LONG else D("120"),
            mark_price=D("100"),
            gap_stress_ratio=D("0.01"),
            liquidation_buffer=D("0.05"),
            funding_rate=D("0.001"),
            trigger_basis="MARK_PRICE",
        ),
    )

    assert build_preview(request).effective_entries == (expected,)


@pytest.mark.unit
@pytest.mark.parametrize("condition", tuple(CurrentPriceCondition))
@pytest.mark.parametrize(
    ("direction", "quote", "entries", "targets", "stop"),
    [
        (
            PositionDirection.LONG,
            Quote(D("94"), D("93"), NOW),
            (D("100"), D("95")),
            (D("110"),),
            D("90"),
        ),
        (
            PositionDirection.SHORT,
            Quote(D("107"), D("106"), NOW),
            (D("100"), D("105")),
            (D("90"),),
            D("110"),
        ),
        (
            PositionDirection.LONG,
            Quote(D("89"), D("88"), NOW),
            (D("100"),),
            (D("110"),),
            D("90"),
        ),
        (
            PositionDirection.LONG,
            Quote(D("111"), D("110"), NOW),
            (D("100"),),
            (D("110"),),
            D("90"),
        ),
        (
            PositionDirection.SHORT,
            Quote(D("112"), D("111"), NOW),
            (D("100"),),
            (D("90"),),
            D("110"),
        ),
        (
            PositionDirection.SHORT,
            Quote(D("90"), D("89"), NOW),
            (D("100"),),
            (D("90"),),
            D("110"),
        ),
    ],
)
def test_every_preview_mode_rejects_next_entry_stop_or_target_crossing(
    condition: CurrentPriceCondition,
    direction: PositionDirection,
    quote: Quote,
    entries: tuple[Decimal, ...],
    targets: tuple[Decimal, ...],
    stop: Decimal,
) -> None:
    with pytest.raises(PreviewError, match="current_price_crossed_ladder"):
        build_preview(
            _preview_request(
                direction=direction,
                quoted_entries=entries,
                targets=targets,
                stop_price=stop,
                quote=quote,
                current_price_condition=condition,
            )
        )


@pytest.mark.unit
@pytest.mark.parametrize("condition", tuple(CurrentPriceCondition))
@pytest.mark.parametrize(
    ("direction", "quote", "entries", "targets", "stop"),
    [
        (
            PositionDirection.LONG,
            Quote(D("99"), D("98"), NOW),
            (D("100"), D("95")),
            (D("110"),),
            D("90"),
        ),
        (
            PositionDirection.SHORT,
            Quote(D("102"), D("101"), NOW),
            (D("100"), D("105")),
            (D("90"),),
            D("110"),
        ),
    ],
)
def test_favorable_price_inside_the_next_interval_remains_valid(
    condition: CurrentPriceCondition,
    direction: PositionDirection,
    quote: Quote,
    entries: tuple[Decimal, ...],
    targets: tuple[Decimal, ...],
    stop: Decimal,
) -> None:
    preview = build_preview(
        _preview_request(
            direction=direction,
            quoted_entries=entries,
            targets=targets,
            stop_price=stop,
            quote=quote,
            current_price_condition=condition,
        )
    )

    assert preview.direction is direction


@pytest.mark.unit
@pytest.mark.parametrize(
    "field",
    ["metadata_hash", "risk_state_hash", "account_state_hash"],
)
def test_confirmation_invalidates_when_any_bound_state_hash_changes(field: str) -> None:
    preview = build_preview(_preview_request())
    confirmations = ConfirmationBook(nonce_factory=lambda: "nonce-1")
    issued = confirmations.issue(preview, NOW, telegram_receipt_ref="receipt:7a2f")
    changed_context = _context(**{field: f"sha256:changed-{field}"})

    with pytest.raises(ConfirmationError, match="context_changed"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=_quote(),
            current_context=changed_context,
            now=NOW + timedelta(seconds=1),
        )

    assert confirmations.status(preview.preview_id) is ConfirmationStatus.INVALIDATED


@pytest.mark.unit
def test_confirmation_binds_nonce_to_exact_preview_and_consumes_it_once() -> None:
    preview = build_preview(_preview_request())
    confirmations = ConfirmationBook(nonce_factory=lambda: "nonce-1")
    issued = confirmations.issue(preview, NOW, telegram_receipt_ref="receipt:7a2f")
    other_preview = build_preview(_preview_request(preview_id="preview-2"))

    with pytest.raises(ConfirmationError, match="preview_mismatch"):
        confirmations.consume(
            preview=other_preview,
            nonce=issued.nonce,
            current_quote=_quote(),
            current_context=_context(),
            now=NOW,
        )

    assert (
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=_quote(),
            current_context=_context(),
            now=NOW,
        ).status
        is ConfirmationStatus.CONSUMED
    )

    with pytest.raises(ConfirmationError, match="confirmation_consumed"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=_quote(),
            current_context=_context(),
            now=NOW,
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("age", "expected_error"),
    [
        (timedelta(seconds=2), None),
        (timedelta(seconds=2, microseconds=1), "quote_stale"),
    ],
)
def test_confirmation_requires_a_quote_no_older_than_two_seconds(
    age: timedelta, expected_error: str | None
) -> None:
    preview = build_preview(
        _preview_request(
            created_at=NOW - timedelta(seconds=3),
            quote=Quote(DEFAULT_ASK, DEFAULT_BID, NOW - timedelta(seconds=3)),
        )
    )
    confirmations = ConfirmationBook(nonce_factory=lambda: "nonce-1")
    issued = confirmations.issue(preview, NOW, telegram_receipt_ref="receipt:7a2f")

    if expected_error is None:
        assert (
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=_quote(age=age),
                current_context=_context(),
                now=NOW,
            ).status
            is ConfirmationStatus.CONSUMED
        )
    else:
        with pytest.raises(ConfirmationError, match=expected_error):
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=_quote(age=age),
                current_context=_context(),
                now=NOW,
            )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("direction", "current_quote", "expected_error"),
    [
        (PositionDirection.LONG, _quote(best_ask=D("100.5")), None),
        (PositionDirection.LONG, _quote(best_ask=D("100.5001")), "adverse_price"),
        (PositionDirection.SHORT, _quote(best_bid=D("98.505")), None),
        (PositionDirection.SHORT, _quote(best_bid=D("98.5049")), "adverse_price"),
    ],
)
def test_confirmation_requires_new_preview_after_more_than_half_percent_adverse_price(
    direction: PositionDirection, current_quote: Quote, expected_error: str | None
) -> None:
    preview = build_preview(
        _preview_request(
            direction=direction,
            quoted_entries=(D("100"),),
            targets=(D("110"),) if direction is PositionDirection.LONG else (D("90"),),
            stop_price=D("90") if direction is PositionDirection.LONG else D("110"),
        )
    )
    confirmations = ConfirmationBook(nonce_factory=lambda: "nonce-1")
    issued = confirmations.issue(preview, NOW, telegram_receipt_ref="receipt:7a2f")

    if expected_error is None:
        assert (
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=current_quote,
                current_context=_context(),
                now=NOW,
            ).status
            is ConfirmationStatus.CONSUMED
        )
    else:
        with pytest.raises(ConfirmationError, match=expected_error):
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=current_quote,
                current_context=_context(),
                now=NOW,
            )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("direction", "entries", "targets", "stop", "current_quote"),
    [
        (
            PositionDirection.LONG,
            (D("100"), D("95")),
            (D("110"),),
            D("90"),
            Quote(D("94"), D("93"), NOW + timedelta(seconds=1)),
        ),
        (
            PositionDirection.SHORT,
            (D("100"), D("105")),
            (D("90"),),
            D("110"),
            Quote(D("107"), D("106"), NOW + timedelta(seconds=1)),
        ),
        (
            PositionDirection.LONG,
            (D("100"),),
            (D("110"),),
            D("90"),
            Quote(D("89"), D("88"), NOW + timedelta(seconds=1)),
        ),
        (
            PositionDirection.LONG,
            (D("100"),),
            (D("110"),),
            D("90"),
            Quote(D("111"), D("110"), NOW + timedelta(seconds=1)),
        ),
        (
            PositionDirection.SHORT,
            (D("100"),),
            (D("90"),),
            D("110"),
            Quote(D("112"), D("111"), NOW + timedelta(seconds=1)),
        ),
        (
            PositionDirection.SHORT,
            (D("100"),),
            (D("90"),),
            D("110"),
            Quote(D("90"), D("89"), NOW + timedelta(seconds=1)),
        ),
    ],
)
def test_confirmation_invalidates_when_current_quote_crosses_any_ladder_boundary(
    direction: PositionDirection,
    entries: tuple[Decimal, ...],
    targets: tuple[Decimal, ...],
    stop: Decimal,
    current_quote: Quote,
) -> None:
    preview = build_preview(
        _preview_request(
            direction=direction,
            quoted_entries=entries,
            targets=targets,
            stop_price=stop,
        )
    )
    confirmations = ConfirmationBook(nonce_factory=lambda: "crossing-nonce")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:crossing",
    )

    with pytest.raises(ConfirmationError, match="price_ladder_crossed"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=current_quote,
            current_context=_context(),
            now=NOW + timedelta(seconds=1),
        )
    assert confirmations.status(preview.preview_id) is ConfirmationStatus.INVALIDATED


@pytest.mark.unit
@pytest.mark.parametrize(
    ("direction", "entries", "targets", "stop", "current_quote"),
    [
        (
            PositionDirection.LONG,
            (D("100"), D("95")),
            (D("110"),),
            D("90"),
            Quote(D("99"), D("98"), NOW + timedelta(seconds=1)),
        ),
        (
            PositionDirection.SHORT,
            (D("100"), D("105")),
            (D("90"),),
            D("110"),
            Quote(D("102"), D("101"), NOW + timedelta(seconds=1)),
        ),
    ],
)
def test_confirmation_allows_favorable_current_quote_inside_next_interval(
    direction: PositionDirection,
    entries: tuple[Decimal, ...],
    targets: tuple[Decimal, ...],
    stop: Decimal,
    current_quote: Quote,
) -> None:
    preview = build_preview(
        _preview_request(
            direction=direction,
            quoted_entries=entries,
            targets=targets,
            stop_price=stop,
        )
    )
    confirmations = ConfirmationBook(nonce_factory=lambda: "favorable-nonce")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:favorable",
    )

    assert (
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=current_quote,
            current_context=_context(),
            now=NOW + timedelta(seconds=1),
        ).status
        is ConfirmationStatus.CONSUMED
    )


@pytest.mark.unit
def test_confirmation_expires_at_sixty_seconds_and_preview_requires_mark_price_stop() -> None:
    preview = build_preview(_preview_request())
    confirmations = ConfirmationBook(nonce_factory=lambda: "nonce-1")
    issued = confirmations.issue(preview, NOW, telegram_receipt_ref="receipt:7a2f")

    with pytest.raises(ConfirmationError, match="confirmation_expired"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=_quote(),
            current_context=_context(),
            now=NOW + timedelta(seconds=60),
        )

    with pytest.raises(PreviewError, match="mark_price_trigger_required"):
        build_preview(
            _preview_request(
                futures=FuturesPreviewInputs(
                    maintenance_margin_rate=D("0.005"),
                    liquidation_price=D("80"),
                    mark_price=D("100"),
                    gap_stress_ratio=D("0.15"),
                    liquidation_buffer=D("0.05"),
                    funding_rate=D("0.001"),
                    trigger_basis="LAST_PRICE",
                )
            )
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("direction", "stop_price", "liquidation_price", "allowed"),
    [
        (PositionDirection.LONG, D("84"), D("80"), False),
        (PositionDirection.LONG, D("84.0001"), D("80"), True),
        (PositionDirection.SHORT, D("114"), D("120"), False),
        (PositionDirection.SHORT, D("113.9999"), D("120"), True),
    ],
)
def test_liquidation_buffer_is_strict_at_the_conservative_boundary(
    direction: PositionDirection,
    stop_price: Decimal,
    liquidation_price: Decimal,
    allowed: bool,
) -> None:
    request = _request(
        direction=direction,
        stop_price=stop_price,
        liquidation_price=liquidation_price,
    )

    assert ManualRiskPolicy().evaluate(request, _snapshot()).allowed is allowed


@pytest.mark.unit
def test_confirmation_store_cas_allows_exactly_one_concurrent_callback() -> None:
    preview = build_preview(_preview_request())
    store = InMemoryConfirmationStore()
    confirmations = ConfirmationBook(
        nonce_factory=lambda: "concurrent-nonce",
        store=store,
    )
    assert isinstance(confirmations.store, ConfirmationStore)
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:7a2f",
    )
    workers = 16
    barrier = Barrier(workers)

    def consume_once() -> str:
        barrier.wait()
        try:
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=_quote(),
                current_context=_context(),
                now=NOW + timedelta(seconds=1),
            )
        except ConfirmationError as error:
            return str(error)
        return "consumed"

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = tuple(executor.map(lambda _: consume_once(), range(workers)))

    assert results.count("consumed") == 1
    assert set(results) == {"consumed", "confirmation_consumed"}
    assert confirmations.status(preview.preview_id) is ConfirmationStatus.CONSUMED


@pytest.mark.unit
@pytest.mark.parametrize(
    "current_quote",
    [
        Quote(D("NaN"), D("99"), NOW),
        Quote(D("100"), D("Infinity"), NOW),
        Quote(D("0"), D("99"), NOW),
        Quote(D("100"), D("-1"), NOW),
        Quote(D("100"), D("99"), NOW.replace(tzinfo=None)),
        Quote(D("100"), D("99"), NOW - timedelta(microseconds=1)),
        Quote(D("100"), D("99"), NOW + timedelta(microseconds=1)),
    ],
)
def test_confirmation_invalidates_malformed_or_regressed_current_quote(
    current_quote: Quote,
) -> None:
    preview = build_preview(_preview_request())
    confirmations = ConfirmationBook(nonce_factory=lambda: "invalid-quote-nonce")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:7a2f",
    )

    with pytest.raises(ConfirmationError, match="invalid_current_quote"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=current_quote,
            current_context=_context(),
            now=NOW,
        )

    assert confirmations.status(preview.preview_id) is ConfirmationStatus.INVALIDATED


@pytest.mark.unit
def test_confirmation_rejects_issue_and_consume_time_regression() -> None:
    preview = build_preview(_preview_request())

    with pytest.raises(ConfirmationError, match="time_regression"):
        ConfirmationBook(nonce_factory=lambda: "early").issue(
            preview,
            NOW - timedelta(microseconds=1),
            telegram_receipt_ref="receipt:7a2f",
        )

    confirmations = ConfirmationBook(nonce_factory=lambda: "late")
    issued = confirmations.issue(
        preview,
        NOW + timedelta(seconds=1),
        telegram_receipt_ref="receipt:7a2f",
    )
    with pytest.raises(ConfirmationError, match="time_regression"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=_quote(),
            current_context=_context(),
            now=NOW,
        )
    assert confirmations.status(preview.preview_id) is ConfirmationStatus.INVALIDATED


@pytest.mark.unit
def test_confirmation_record_binds_nonidentifying_telegram_receipt_and_preview_hash() -> None:
    preview = build_preview(_preview_request())
    confirmations = ConfirmationBook(nonce_factory=lambda: "bound-nonce")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:7a2f",
    )

    record = confirmations.consume(
        preview=preview,
        nonce=issued.nonce,
        current_quote=_quote(),
        current_context=_context(),
        now=NOW,
    )

    assert record.telegram_receipt_ref == "receipt:7a2f"
    assert record.preview_hash == preview.preview_hash
    assert "bound-nonce" not in repr(record)


@pytest.mark.unit
@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(
            lambda preview: replace(preview, environment=TradingEnvironment.LIVE),
            id="environment",
        ),
        pytest.param(
            lambda preview: replace(preview, mode=TradingMode.AUTOMATED),
            id="mode",
        ),
        pytest.param(
            lambda preview: replace(preview, masked_subaccount="bot-***-changed"),
            id="masked-subaccount",
        ),
        pytest.param(lambda preview: replace(preview, live_locked=False), id="live-lock"),
        pytest.param(lambda preview: replace(preview, live_epoch=8), id="live-epoch"),
        pytest.param(
            lambda preview: replace(preview, risk_policy_version="MANUAL_V2"),
            id="policy-version",
        ),
        pytest.param(
            lambda preview: replace(preview, risk_policy_hash="sha256:other-policy"),
            id="policy-hash",
        ),
        pytest.param(
            lambda preview: replace(
                preview,
                limit_utilization=(("planned_loss", D("0.005")),),
            ),
            id="limit-utilization",
        ),
        pytest.param(
            lambda preview: replace(
                preview,
                limit_remaining=(("planned_loss", D("0")),),
            ),
            id="limit-remaining",
        ),
        pytest.param(
            lambda preview: replace(preview, entry_amounts=(D("499"), D("501"))),
            id="entry-amounts",
        ),
        pytest.param(
            lambda preview: replace(
                preview,
                economic_base_entry_quantities=(D("4.99"), D("5.273")),
            ),
            id="entry-quantities",
        ),
        pytest.param(
            lambda preview: replace(
                preview,
                economic_base_target_quantities=(D("10.262"),),
            ),
            id="target-quantities",
        ),
        pytest.param(
            lambda preview: replace(preview, price_tick=D("0.1")),
            id="price-tick",
        ),
        pytest.param(
            lambda preview: replace(preview, estimated_funding=D("2")),
            id="funding",
        ),
        pytest.param(lambda preview: replace(preview, leverage=D("5")), id="leverage"),
        pytest.param(lambda preview: replace(preview, notional=D("999")), id="notional"),
    ],
)
def test_preview_hash_binds_every_required_display_field(
    mutate: Callable[[OrderPreview], OrderPreview],
) -> None:
    preview = build_preview(_preview_request())

    assert mutate(preview).preview_hash != preview.preview_hash


@pytest.mark.unit
def test_quantity_quantization_is_context_independent_and_rejects_dust() -> None:
    request = _preview_request()
    with localcontext() as context:
        context.prec = 6
        low_precision = build_preview(request)
    with localcontext() as context:
        context.prec = 50
        high_precision = build_preview(request)

    assert low_precision == high_precision
    assert low_precision.preview_hash == high_precision.preview_hash

    with pytest.raises(PreviewError, match="dust_quantity"):
        build_preview(
            _preview_request(
                budget=D("0.01"),
                quantity_quantum=D("1"),
                quoted_entries=(D("100"),),
            )
        )


@pytest.mark.unit
def test_adverse_price_and_liquidation_buffer_ignore_caller_decimal_context() -> None:
    preview = build_preview(
        _preview_request(
            quoted_entries=(D("100"),),
            targets=(D("110"),),
            stop_price=D("90"),
        )
    )
    confirmations = ConfirmationBook(nonce_factory=lambda: "context-nonce")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:7a2f",
    )
    with localcontext() as context:
        context.prec = 4
        with pytest.raises(ConfirmationError, match="adverse_price"):
            confirmations.consume(
                preview=preview,
                nonce=issued.nonce,
                current_quote=_quote(best_ask=D("100.5001")),
                current_context=_context(),
                now=NOW,
            )

    near_boundary = FuturesPreviewInputs(
        maintenance_margin_rate=D("0.005"),
        liquidation_price=D("80.000001"),
        mark_price=D("100"),
        gap_stress_ratio=D("0.01"),
        liquidation_buffer=D("0.05"),
        funding_rate=D("0.001"),
        trigger_basis="MARK_PRICE",
    )
    with localcontext() as context:
        context.prec = 4
        with pytest.raises(PreviewError, match="liquidation_buffer"):
            build_preview(
                _preview_request(
                    quoted_entries=(D("100"),),
                    targets=(D("110"),),
                    price_tick=D("0.0000001"),
                    stop_price=D("84.0000005"),
                    futures=near_boundary,
                )
            )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("direction", "liquidation_price", "stop_price", "expected_error"),
    [
        (PositionDirection.LONG, D("100"), D("90"), "liquidation_direction_invalid"),
        (PositionDirection.SHORT, D("100"), D("110"), "liquidation_direction_invalid"),
        (PositionDirection.LONG, D("80"), D("84"), "liquidation_buffer"),
        (PositionDirection.SHORT, D("120"), D("114"), "liquidation_buffer"),
    ],
)
def test_preview_enforces_positive_liquidation_distance_and_stop_buffer(
    direction: PositionDirection,
    liquidation_price: Decimal,
    stop_price: Decimal,
    expected_error: str,
) -> None:
    futures = FuturesPreviewInputs(
        maintenance_margin_rate=D("0.005"),
        liquidation_price=liquidation_price,
        mark_price=D("100"),
        gap_stress_ratio=D("0.15"),
        liquidation_buffer=D("0.05"),
        funding_rate=D("0.001"),
        trigger_basis="MARK_PRICE",
    )
    entries = (D("100"),)
    targets = (D("110"),) if direction is PositionDirection.LONG else (D("90"),)

    with pytest.raises(PreviewError, match=expected_error):
        build_preview(
            _preview_request(
                direction=direction,
                quoted_entries=entries,
                targets=targets,
                stop_price=stop_price,
                futures=futures,
            )
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("request_changes", "snapshot_changes", "code"),
    [
        ({"planned_loss": D("NaN")}, {}, RiskCode.INVALID_REQUEST),
        ({"leverage": D("0")}, {}, RiskCode.INVALID_REQUEST),
        ({"market": "PERPETUAL"}, {}, RiskCode.INVALID_REQUEST),
        ({"direction": "LONG"}, {}, RiskCode.INVALID_REQUEST),
        (
            {"market": MarketType.SPOT, "direction": PositionDirection.SHORT},
            {},
            RiskCode.INVALID_REQUEST,
        ),
        ({}, {"daily_loss": D("0.02")}, RiskCode.DAILY_LOSS_LIMIT),
        ({}, {"drawdown": D("0.05")}, RiskCode.DRAWDOWN_LIMIT),
    ],
)
def test_manual_policy_fails_closed_for_malformed_and_loss_latched_state(
    request_changes: dict[str, object],
    snapshot_changes: dict[str, object],
    code: RiskCode,
) -> None:
    decision = ManualRiskPolicy().evaluate(
        _request(**request_changes),
        _snapshot(**snapshot_changes),
    )

    assert not decision.allowed
    assert code in decision.codes


@pytest.mark.unit
def test_reservations_include_existing_risk_before_accepting_a_new_owner() -> None:
    book = ReservationBook(ManualRiskPolicy())
    snapshot = _snapshot(aggregate_open_risk=D("120"), manual_intents=0)
    book.reserve("preview-a", _request(symbol="A_USDT", base_asset="A"), snapshot)

    with pytest.raises(ReservationConflictError, match="AGGREGATE_RISK_LIMIT"):
        book.reserve("preview-b", _request(symbol="B_USDT", base_asset="B"), snapshot)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("direction", "liquidation_price", "mark_price"),
    [
        (PositionDirection.LONG, D("100"), D("100")),
        (PositionDirection.LONG, D("101"), D("100")),
        (PositionDirection.SHORT, D("100"), D("100")),
        (PositionDirection.SHORT, D("99"), D("100")),
    ],
)
def test_policy_rejects_liquidation_on_the_wrong_side_of_authoritative_mark(
    direction: PositionDirection,
    liquidation_price: Decimal,
    mark_price: Decimal,
) -> None:
    decision = ManualRiskPolicy().evaluate(
        _request(
            direction=direction,
            liquidation_price=liquidation_price,
            mark_price=mark_price,
            stop_price=D("90") if direction is PositionDirection.LONG else D("110"),
        ),
        _snapshot(),
    )

    assert not decision.allowed
    assert RiskCode.LIQUIDATION_DIRECTION in decision.codes


@pytest.mark.unit
def test_preview_to_policy_preserves_authoritative_futures_risk_values() -> None:
    preview = build_preview(_preview_request())
    request = preview.to_risk_request(equity=D("200000"))

    assert request.mark_price == D("100")
    assert request.liquidation_price == D("80")
    assert request.liquidation_buffer == D("0.05")
    assert request.stop_price == preview.stop_price
    assert request.planned_loss == preview.planned_loss
    assert request.gap_stressed_loss == preview.gap_stressed_loss
    assert ManualRiskPolicy().evaluate(request, _snapshot()).allowed


@pytest.mark.unit
def test_risk_decision_reports_every_manual_v1_limit_dimension() -> None:
    decision = ManualRiskPolicy().evaluate(_request(), _snapshot())

    assert decision.utilization["leverage"] == D("0.8")
    assert decision.utilization["concurrent_manual_intents"] == D(
        "0.66666666666666666666666666666666666666666666666666666666666666666666666666666667"
    )
    assert decision.utilization["daily_loss"] == D("0.01")
    assert decision.utilization["drawdown"] == D("0.04")
    assert decision.remaining["leverage"] == D("1")
    assert decision.remaining["concurrent_manual_intents"] == D("1")
    assert decision.remaining["daily_loss"] == D("0.01")
    assert decision.remaining["drawdown"] == D("0.01")


@pytest.mark.unit
@pytest.mark.parametrize("field", ["limit_utilization", "limit_remaining"])
@pytest.mark.parametrize("mutation", ["missing", "extra", "duplicate"])
def test_preview_requires_exact_manual_v1_limit_keys(field: str, mutation: str) -> None:
    original = MANUAL_LIMIT_UTILIZATION if field == "limit_utilization" else MANUAL_LIMIT_REMAINING
    if mutation == "missing":
        changed = original[:-1]
    elif mutation == "extra":
        changed = (*original, ("unknown_limit", D("0")))
    else:
        changed = (*original, original[0])

    with pytest.raises(PreviewError, match="manual_v1_limit_keys_required"):
        build_preview(_preview_request(**{field: changed}))


@pytest.mark.unit
@pytest.mark.parametrize(
    "changes",
    [
        {"quoted_entries": (D("100.005"),)},
        {"targets": (D("110.005"),)},
        {"stop_price": D("90.005")},
        {
            "quoted_entries": (D("100"),),
            "quote": Quote(D("99.005"), D("99"), NOW),
        },
    ],
)
def test_preview_rejects_every_off_tick_order_price(changes: dict[str, object]) -> None:
    with pytest.raises(PreviewError, match="price_tick_alignment_required"):
        build_preview(_preview_request(**changes))


@pytest.mark.unit
def test_crossed_order_book_fails_closed_at_preview_and_confirmation() -> None:
    crossed = Quote(D("100"), D("101"), NOW)
    with pytest.raises(PreviewError, match="crossed_order_book"):
        build_preview(_preview_request(quote=crossed))

    preview = build_preview(_preview_request())
    confirmations = ConfirmationBook(nonce_factory=lambda: "crossed-book")
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:crossed-book",
    )
    with pytest.raises(ConfirmationError, match="invalid_current_quote"):
        confirmations.consume(
            preview=preview,
            nonce=issued.nonce,
            current_quote=replace(crossed, captured_at=NOW + timedelta(seconds=1)),
            current_context=_context(),
            now=NOW + timedelta(seconds=1),
        )
    assert confirmations.status(preview.preview_id) is ConfirmationStatus.INVALIDATED


@pytest.mark.unit
def test_store_compare_and_set_rejects_all_but_one_stale_expected_record() -> None:
    preview = build_preview(_preview_request())
    store = InMemoryConfirmationStore()
    confirmations = ConfirmationBook(nonce_factory=lambda: "direct-cas", store=store)
    issued = confirmations.issue(
        preview,
        NOW,
        telegram_receipt_ref="receipt:direct-cas",
    )
    nonce_hash = hashlib.sha256(issued.nonce.encode("utf-8")).hexdigest()
    observed = store.get_by_nonce_hash(nonce_hash)
    assert observed is not None
    updated = replace(
        observed,
        status=ConfirmationStatus.CONSUMED,
        consumed_at=NOW + timedelta(seconds=1),
    )
    workers = 16
    barrier = Barrier(workers)

    def compete_with_same_stale_expected() -> bool:
        barrier.wait()
        return store.compare_and_set(
            nonce_hash,
            ConfirmationStatus.PENDING,
            updated,
        )

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = tuple(executor.map(lambda _: compete_with_same_stale_expected(), range(workers)))

    assert results.count(True) == 1
    assert results.count(False) == workers - 1
