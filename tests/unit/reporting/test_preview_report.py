"""Secret-safe deterministic Telegram preview reporting contracts."""

from dataclasses import fields, replace
from decimal import Decimal

import pytest

from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.reporting.preview import (
    PreviewReport,
    ReportContext,
    ReportingError,
    RiskLimitStatus,
    render_preview_report,
)
from money_pipe.risk.preview import TradingEnvironment, TradingMode

PREVIEW_REF = "sha256:" + "a" * 64
CONFIRMATION_REF = "sha256:" + "b" * 64


def report_context() -> ReportContext:
    return ReportContext(
        environment=TradingEnvironment.TESTNET,
        mode=TradingMode.MANUAL,
        market=MarketType.PERPETUAL,
        masked_account="bot-***-7f2a",
        live_locked=True,
        live_epoch=4,
        risk_policy_epoch=7,
        risk_policy_version="MANUAL_V1",
        risk_limits=(
            RiskLimitStatus(
                name="planned_loss",
                utilization=Decimal("0.0030"),
                remaining=Decimal("0.0020"),
            ),
            RiskLimitStatus(
                name="aggregate_open_risk",
                utilization=Decimal("0.0100"),
                remaining=Decimal("0.0100"),
            ),
        ),
    )


def preview_report() -> PreviewReport:
    return PreviewReport(
        context=report_context(),
        preview_ref=PREVIEW_REF,
        confirmation_ref=CONFIRMATION_REF,
        symbol="BTC_USDT",
        direction=PositionDirection.LONG,
        entry_amounts=(Decimal("500.00"), Decimal("500.00")),
        entry_quantities=(Decimal("0.0075"), Decimal("0.0080")),
        target_prices=(Decimal("68000.0"), Decimal("70000.0")),
        target_quantities=(Decimal("0.00775"), Decimal("0.00775")),
        stop_price=Decimal("62000.0"),
        estimated_fee=Decimal("1.20"),
        estimated_slippage=Decimal("2.30"),
        estimated_funding=Decimal("0.40"),
        planned_loss=Decimal("45.00"),
        gap_stressed_loss=Decimal("62.50"),
        leverage=Decimal("4"),
        notional=Decimal("5000.00"),
        futures_margin=Decimal("1000.00"),
        futures_maintenance_margin=Decimal("25.00"),
        liquidation_distance=Decimal("0.20"),
    )


@pytest.mark.unit
def test_preview_report_has_fixed_korean_order_and_every_required_risk_label() -> None:
    assert render_preview_report(preview_report()) == "\n".join(
        (
            "[거래 미리보기]",
            "환경: TESTNET",
            "모드: MANUAL",
            "시장: PERPETUAL",
            "계정: bot-***-7f2a",
            "실거래 잠금: LOCKED (live_epoch=4)",
            "보호 상태: TESTNET_ONLY_UNVERIFIED",
            "리스크 정책: MANUAL_V1 (risk_policy_epoch=7)",
            "위험 한도:",
            "- aggregate_open_risk: 사용=0.01, 잔여=0.01",
            "- planned_loss: 사용=0.003, 잔여=0.002",
            f"확인 결속: 미리보기={PREVIEW_REF}, 확인={CONFIRMATION_REF}",
            "종목: BTC_USDT",
            "방향: LONG",
            "진입 1: 금액=500, 수량=0.0075",
            "진입 2: 금액=500, 수량=0.008",
            "목표 1: 가격=68000, 수량=0.00775",
            "목표 2: 가격=70000, 수량=0.00775",
            "손절: 62000",
            "노출: 명목=5000, 레버리지=4, 선물 증거금=1000, 유지 증거금=25, 강제청산 거리=0.2",
            "비용: 수수료=1.2, 슬리피지=2.3, 예상 펀딩=0.4",
            "손실: 계획=45, 갭 스트레스=62.5",
            "경고: 계획 손실은 보장되지 않습니다 (planned loss not guaranteed).",
        )
    )


@pytest.mark.unit
def test_spot_automated_preview_explicitly_labels_market_and_no_futures_margin() -> None:
    context = replace(
        report_context(),
        mode=TradingMode.AUTOMATED,
        market=MarketType.SPOT,
        live_locked=False,
    )
    report = replace(
        preview_report(),
        context=context,
        leverage=Decimal("1"),
        futures_margin=None,
        futures_maintenance_margin=None,
        liquidation_distance=None,
    )

    rendered = render_preview_report(report)

    assert "모드: AUTOMATED" in rendered
    assert "시장: SPOT" in rendered
    assert "실거래 잠금: UNLOCKED (live_epoch=4)" in rendered
    assert "레버리지=1" in rendered
    assert "선물 증거금=N/A" in rendered
    assert "유지 증거금=N/A" in rendered
    assert "강제청산 거리=N/A" in rendered


@pytest.mark.unit
def test_testnet_preview_displays_unverified_protection_marker() -> None:
    rendered = render_preview_report(preview_report())

    assert "보호 상태: TESTNET_ONLY_UNVERIFIED" in rendered


@pytest.mark.unit
def test_reporting_dtos_have_no_raw_ingress_or_secret_identity_fields() -> None:
    field_names = {
        field.name
        for dto in (RiskLimitStatus, ReportContext, PreviewReport)
        for field in fields(dto)
    }
    forbidden = {
        "original_text",
        "raw_text",
        "api_key",
        "api_secret",
        "bot_token",
        "user_id",
        "chat_id",
        "nonce",
    }
    assert field_names.isdisjoint(forbidden)


@pytest.mark.unit
def test_preview_report_requires_explicit_leverage_and_liquidation_risk_fields() -> None:
    field_names = {field.name for field in fields(PreviewReport)}

    assert {
        "leverage",
        "futures_maintenance_margin",
        "liquidation_distance",
    } <= field_names


@pytest.mark.unit
def test_preview_rejects_unsafe_preview_reference_without_reflecting_it() -> None:
    unsafe_value = "preview\nsecret"
    with pytest.raises(ReportingError) as captured:
        replace(preview_report(), preview_ref=unsafe_value)

    assert captured.value.code == "canonical_preview_ref_required"
    assert str(captured.value) == "canonical_preview_ref_required"
    assert unsafe_value not in repr(captured.value)


@pytest.mark.unit
def test_preview_rejects_raw_confirmation_nonce_without_reflecting_it() -> None:
    unsafe_value = "raw-confirmation-nonce"
    with pytest.raises(ReportingError) as captured:
        replace(preview_report(), confirmation_ref=unsafe_value)

    assert captured.value.code == "canonical_confirmation_ref_required"
    assert str(captured.value) == "canonical_confirmation_ref_required"
    assert unsafe_value not in repr(captured.value)


@pytest.mark.unit
def test_raw_account_and_control_characters_fail_with_secret_safe_error() -> None:
    raw_account = "private-account-123456"
    with pytest.raises(ReportingError) as captured:
        replace(report_context(), masked_account=raw_account)

    assert captured.value.code == "masked_account_required"
    assert str(captured.value) == "masked_account_required"
    assert raw_account not in repr(captured.value)

    with pytest.raises(ReportingError, match="safe_token_required"):
        replace(preview_report(), symbol="BTC_USDT\nsecret")


@pytest.mark.unit
def test_context_rejects_runtime_enum_bool_epoch_and_risk_limit_malformed_values() -> None:
    with pytest.raises(ReportingError, match="report_environment_required"):
        replace(report_context(), environment="TESTNET")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="report_mode_required"):
        replace(report_context(), mode="MANUAL")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="report_market_required"):
        replace(report_context(), market="PERPETUAL")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="live_lock_required"):
        replace(report_context(), live_locked=1)  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="nonnegative_epoch_required"):
        replace(report_context(), live_epoch=True)
    with pytest.raises(ReportingError, match="risk_limits_tuple_required"):
        replace(report_context(), risk_limits=[])  # type: ignore[arg-type]
    duplicate = report_context().risk_limits[0]
    with pytest.raises(ReportingError, match="duplicate_risk_limit"):
        replace(report_context(), risk_limits=(duplicate, duplicate))


@pytest.mark.unit
def test_context_rejects_unsafe_policy_and_each_invalid_risk_limit_shape() -> None:
    with pytest.raises(ReportingError, match="risk_policy_version_required"):
        replace(report_context(), risk_policy_version="MANUAL_V1\nsecret")
    with pytest.raises(ReportingError, match="risk_limits_required"):
        replace(report_context(), risk_limits=())
    with pytest.raises(ReportingError, match="risk_limit_status_required"):
        replace(report_context(), risk_limits=("planned_loss",))  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="risk_limit_name_required"):
        RiskLimitStatus("Unsafe Name", Decimal("0"), Decimal("1"))
    with pytest.raises(ReportingError, match="nonnegative_risk_limit_required"):
        RiskLimitStatus("planned_loss", Decimal("-1"), Decimal("1"))


@pytest.mark.unit
def test_preview_rejects_malformed_decimal_shape_and_market_specific_margin() -> None:
    with pytest.raises(ReportingError, match="finite_decimal_required"):
        replace(preview_report(), estimated_fee=Decimal("NaN"))
    with pytest.raises(ReportingError, match="decimal_required"):
        replace(preview_report(), estimated_slippage="2.3")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="nonnegative_cost_required"):
        replace(preview_report(), planned_loss=Decimal("-1"))
    with pytest.raises(ReportingError, match="preview_tuple_required"):
        replace(preview_report(), entry_amounts=[Decimal("500")])  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="entry_shape_mismatch"):
        replace(preview_report(), entry_amounts=(Decimal("500"),))
    with pytest.raises(ReportingError, match="futures_margin_required"):
        replace(preview_report(), futures_margin=None)
    with pytest.raises(ReportingError, match="spot_futures_margin_forbidden"):
        replace(
            preview_report(),
            context=replace(report_context(), market=MarketType.SPOT),
            leverage=Decimal("1"),
            futures_maintenance_margin=None,
            liquidation_distance=None,
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("changes", "error_code"),
    [
        ({"leverage": Decimal("0")}, "positive_leverage_required"),
        ({"leverage": Decimal("NaN")}, "positive_leverage_required"),
        (
            {"futures_maintenance_margin": None},
            "futures_maintenance_margin_required",
        ),
        (
            {"futures_maintenance_margin": Decimal("-0.01")},
            "futures_maintenance_margin_required",
        ),
        ({"liquidation_distance": None}, "liquidation_distance_required"),
        (
            {"liquidation_distance": Decimal("0")},
            "liquidation_distance_required",
        ),
    ],
)
def test_perpetual_preview_requires_valid_leverage_and_liquidation_risk(
    changes: dict[str, object],
    error_code: str,
) -> None:
    with pytest.raises(ReportingError) as captured:
        replace(preview_report(), **changes)

    assert captured.value.code == error_code
    assert str(captured.value) == error_code


@pytest.mark.unit
@pytest.mark.parametrize(
    ("changes", "error_code"),
    [
        ({"leverage": Decimal("2")}, "spot_leverage_one_required"),
        (
            {"futures_maintenance_margin": Decimal("0")},
            "spot_futures_risk_forbidden",
        ),
        (
            {"liquidation_distance": Decimal("0.1")},
            "spot_futures_risk_forbidden",
        ),
    ],
)
def test_spot_preview_forbids_leverage_and_futures_only_risk_fields(
    changes: dict[str, object],
    error_code: str,
) -> None:
    spot = replace(
        preview_report(),
        context=replace(report_context(), market=MarketType.SPOT),
        leverage=Decimal("1"),
        futures_margin=None,
        futures_maintenance_margin=None,
        liquidation_distance=None,
    )

    with pytest.raises(ReportingError) as captured:
        replace(spot, **changes)

    assert captured.value.code == error_code
    assert str(captured.value) == error_code


@pytest.mark.unit
def test_preview_rejects_context_direction_target_and_economic_inconsistency() -> None:
    with pytest.raises(ReportingError, match="report_context_required"):
        replace(preview_report(), context="unsafe")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="position_direction_required"):
        replace(preview_report(), direction="LONG")  # type: ignore[arg-type]
    with pytest.raises(ReportingError, match="target_shape_mismatch"):
        replace(preview_report(), target_quantities=(Decimal("0.01"),))
    with pytest.raises(ReportingError, match="positive_preview_value_required"):
        replace(
            preview_report(),
            entry_quantities=(Decimal("0"), Decimal("0.008")),
        )
    with pytest.raises(ReportingError, match="positive_preview_value_required"):
        replace(preview_report(), stop_price=Decimal("0"))
    with pytest.raises(ReportingError, match="gap_loss_below_planned_loss"):
        replace(preview_report(), gap_stressed_loss=Decimal("44"))


@pytest.mark.unit
def test_preview_renderer_requires_exact_dto_and_never_reflects_invalid_input() -> None:
    unsafe_payload = "bot-token:123456:private"
    with pytest.raises(ReportingError) as captured:
        render_preview_report(unsafe_payload)  # type: ignore[arg-type]

    assert captured.value.code == "preview_report_required"
    assert unsafe_payload not in str(captured.value)
