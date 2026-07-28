"""Deterministic, secret-safe Telegram preview reporting."""

import re
from dataclasses import dataclass
from decimal import Decimal

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import canonical_decimal_text
from money_pipe.risk.preview import TradingEnvironment, TradingMode

_MASKED_ACCOUNT = re.compile(r"[A-Za-z0-9._:-]{1,32}\*{3}[A-Za-z0-9._:-]{1,32}\Z")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_RISK_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_SYMBOL = re.compile(r"[A-Z0-9]{1,32}_[A-Z0-9]{1,32}\Z")
_PLANNED_LOSS_WARNING = "경고: 계획 손실은 보장되지 않습니다 (planned loss not guaranteed)."


class ReportingError(SafeDomainError):
    """Stable reporting rejection that never reflects unsafe input."""


@dataclass(frozen=True, slots=True)
class RiskLimitStatus:
    """One deterministically rendered risk utilization and remaining pair."""

    name: str
    utilization: Decimal
    remaining: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _RISK_NAME.fullmatch(self.name) is None:
            raise ReportingError("risk_limit_name_required")
        _require_decimals(self.utilization, self.remaining)
        if self.utilization < 0 or self.remaining < 0:
            raise ReportingError("nonnegative_risk_limit_required")


@dataclass(frozen=True, slots=True)
class ReportContext:
    """Secret-free authority and risk context required on every report."""

    environment: TradingEnvironment
    mode: TradingMode
    market: MarketType
    masked_account: str
    live_locked: bool
    live_epoch: int
    risk_policy_epoch: int
    risk_policy_version: str
    risk_limits: tuple[RiskLimitStatus, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.environment, TradingEnvironment):
            raise ReportingError("report_environment_required")
        if not isinstance(self.mode, TradingMode):
            raise ReportingError("report_mode_required")
        if not isinstance(self.market, MarketType):
            raise ReportingError("report_market_required")
        if (
            not isinstance(self.masked_account, str)
            or _MASKED_ACCOUNT.fullmatch(self.masked_account) is None
        ):
            raise ReportingError("masked_account_required")
        if not isinstance(self.live_locked, bool):
            raise ReportingError("live_lock_required")
        _require_epoch(self.live_epoch)
        _require_epoch(self.risk_policy_epoch)
        if (
            not isinstance(self.risk_policy_version, str)
            or _SAFE_TOKEN.fullmatch(self.risk_policy_version) is None
        ):
            raise ReportingError("risk_policy_version_required")
        if not isinstance(self.risk_limits, tuple):
            raise ReportingError("risk_limits_tuple_required")
        if not self.risk_limits:
            raise ReportingError("risk_limits_required")
        if any(not isinstance(value, RiskLimitStatus) for value in self.risk_limits):
            raise ReportingError("risk_limit_status_required")
        names = tuple(value.name for value in self.risk_limits)
        if len(names) != len(set(names)):
            raise ReportingError("duplicate_risk_limit")
        object.__setattr__(
            self,
            "risk_limits",
            tuple(sorted(self.risk_limits, key=lambda value: value.name)),
        )


@dataclass(frozen=True, slots=True)
class PreviewReport:
    """Validated display-only economics for a Telegram order preview."""

    context: ReportContext
    preview_ref: str
    confirmation_ref: str
    symbol: str
    direction: PositionDirection
    entry_amounts: tuple[Decimal, ...]
    entry_quantities: tuple[Decimal, ...]
    target_prices: tuple[Decimal, ...]
    target_quantities: tuple[Decimal, ...]
    stop_price: Decimal
    estimated_fee: Decimal
    estimated_slippage: Decimal
    estimated_funding: Decimal
    planned_loss: Decimal
    gap_stressed_loss: Decimal
    leverage: Decimal
    notional: Decimal
    futures_margin: Decimal | None
    futures_maintenance_margin: Decimal | None
    liquidation_distance: Decimal | None

    def __post_init__(self) -> None:
        if not isinstance(self.context, ReportContext):
            raise ReportingError("report_context_required")
        _require_canonical_reference(self.preview_ref, "canonical_preview_ref_required")
        _require_canonical_reference(
            self.confirmation_ref,
            "canonical_confirmation_ref_required",
        )
        _require_safe_symbol(self.symbol)
        if not isinstance(self.direction, PositionDirection):
            raise ReportingError("position_direction_required")
        sequences = (
            self.entry_amounts,
            self.entry_quantities,
            self.target_prices,
            self.target_quantities,
        )
        if any(not isinstance(values, tuple) for values in sequences):
            raise ReportingError("preview_tuple_required")
        if not self.entry_amounts or len(self.entry_amounts) != len(self.entry_quantities):
            raise ReportingError("entry_shape_mismatch")
        if not self.target_prices or len(self.target_prices) != len(self.target_quantities):
            raise ReportingError("target_shape_mismatch")
        _require_decimals(*(value for values in sequences for value in values))
        if any(value <= 0 for values in sequences for value in values):
            raise ReportingError("positive_preview_value_required")
        _require_decimals(
            self.stop_price,
            self.estimated_fee,
            self.estimated_slippage,
            self.estimated_funding,
            self.planned_loss,
            self.gap_stressed_loss,
            self.notional,
        )
        if self.stop_price <= 0 or self.notional <= 0:
            raise ReportingError("positive_preview_value_required")
        if any(
            value < 0
            for value in (
                self.estimated_fee,
                self.estimated_slippage,
                self.estimated_funding,
                self.planned_loss,
                self.gap_stressed_loss,
            )
        ):
            raise ReportingError("nonnegative_cost_required")
        if self.gap_stressed_loss < self.planned_loss:
            raise ReportingError("gap_loss_below_planned_loss")
        if not _positive_decimal(self.leverage):
            raise ReportingError("positive_leverage_required")
        if self.context.market is MarketType.PERPETUAL:
            if not _positive_decimal(self.futures_margin):
                raise ReportingError("futures_margin_required")
            if not _nonnegative_decimal(self.futures_maintenance_margin):
                raise ReportingError("futures_maintenance_margin_required")
            if not _positive_decimal(self.liquidation_distance):
                raise ReportingError("liquidation_distance_required")
        else:
            if self.leverage != Decimal(1):
                raise ReportingError("spot_leverage_one_required")
            if self.futures_margin is not None:
                raise ReportingError("spot_futures_margin_forbidden")
            if self.futures_maintenance_margin is not None or self.liquidation_distance is not None:
                raise ReportingError("spot_futures_risk_forbidden")


def render_preview_report(report: PreviewReport) -> str:
    """Render one fixed-order Korean-first Telegram preview."""
    if not isinstance(report, PreviewReport):
        raise ReportingError("preview_report_required")
    lines = ["[거래 미리보기]", *_context_lines(report.context)]
    lines.extend(
        (
            f"확인 결속: 미리보기={report.preview_ref}, 확인={report.confirmation_ref}",
            f"종목: {report.symbol}",
            f"방향: {report.direction.value}",
        )
    )
    lines.extend(
        f"진입 {index}: 금액={_decimal(amount)}, 수량={_decimal(quantity)}"
        for index, (amount, quantity) in enumerate(
            zip(report.entry_amounts, report.entry_quantities, strict=True),
            start=1,
        )
    )
    lines.extend(
        f"목표 {index}: 가격={_decimal(price)}, 수량={_decimal(quantity)}"
        for index, (price, quantity) in enumerate(
            zip(report.target_prices, report.target_quantities, strict=True),
            start=1,
        )
    )
    margin = "N/A" if report.futures_margin is None else _decimal(report.futures_margin)
    maintenance_margin = (
        "N/A"
        if report.futures_maintenance_margin is None
        else _decimal(report.futures_maintenance_margin)
    )
    liquidation_distance = (
        "N/A" if report.liquidation_distance is None else _decimal(report.liquidation_distance)
    )
    lines.extend(
        (
            f"손절: {_decimal(report.stop_price)}",
            "노출: "
            f"명목={_decimal(report.notional)}, "
            f"레버리지={_decimal(report.leverage)}, "
            f"선물 증거금={margin}, "
            f"유지 증거금={maintenance_margin}, "
            f"강제청산 거리={liquidation_distance}",
            "비용: "
            f"수수료={_decimal(report.estimated_fee)}, "
            f"슬리피지={_decimal(report.estimated_slippage)}, "
            f"예상 펀딩={_decimal(report.estimated_funding)}",
            "손실: "
            f"계획={_decimal(report.planned_loss)}, "
            f"갭 스트레스={_decimal(report.gap_stressed_loss)}",
            _PLANNED_LOSS_WARNING,
        )
    )
    return "\n".join(lines)


def _context_lines(context: ReportContext) -> tuple[str, ...]:
    lock = "LOCKED" if context.live_locked else "UNLOCKED"
    protection_lines = (
        ("보호 상태: TESTNET_ONLY_UNVERIFIED",)
        if context.environment is TradingEnvironment.TESTNET
        else ()
    )
    risk_lines = tuple(
        f"- {limit.name}: 사용={_decimal(limit.utilization)}, 잔여={_decimal(limit.remaining)}"
        for limit in context.risk_limits
    )
    lines = (
        f"환경: {context.environment.value}",
        f"모드: {context.mode.value}",
        f"시장: {context.market.value}",
        f"계정: {context.masked_account}",
        f"실거래 잠금: {lock} (live_epoch={context.live_epoch})",
        "리스크 정책: "
        f"{context.risk_policy_version} (risk_policy_epoch={context.risk_policy_epoch})",
        "위험 한도:",
        *risk_lines,
    )
    return (*lines[:5], *protection_lines, *lines[5:])


def _require_safe_symbol(value: object) -> None:
    if not isinstance(value, str) or _SYMBOL.fullmatch(value) is None:
        raise ReportingError("safe_token_required")


def _require_canonical_reference(value: object, error_code: str) -> None:
    if not isinstance(value, str) or not is_canonical_sha256_reference(value):
        raise ReportingError(error_code)


def _require_epoch(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ReportingError("nonnegative_epoch_required")


def _require_decimals(*values: object) -> None:
    for value in values:
        if not isinstance(value, Decimal):
            raise ReportingError("decimal_required")
        if not value.is_finite():
            raise ReportingError("finite_decimal_required")


def _positive_decimal(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _nonnegative_decimal(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value >= 0


def _decimal(value: Decimal) -> str:
    return canonical_decimal_text(value)
