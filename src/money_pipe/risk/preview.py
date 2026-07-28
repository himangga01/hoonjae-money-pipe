"""Deterministic, fail-closed manual order previews."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DecimalException,
    localcontext,
)
from enum import StrEnum

from money_pipe.domain.enums import MarketType, PositionDirection, VenueQuantityUnit
from money_pipe.domain.errors import QuantizationError, UtcDatetimeError
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.domain.values import canonical_decimal_text, ensure_utc, quantize_quantity
from money_pipe.risk.policy import RiskRequest
from money_pipe.signals.models import CurrentPriceCondition

_QUOTE_MAX_AGE = timedelta(seconds=2)
_PREVIEW_TTL = timedelta(seconds=60)
_CALCULATION_PRECISION = 80
_CALCULATION_MAX_EXPONENT = 100_000
_MAX_INPUT_ADJUSTED_EXPONENT = 10_000
# This matches policy input validation and leaves guard digits for safety products.
_MAX_INPUT_SIGNIFICANT_DIGITS = 32
_PREVIEW_DECIMAL_CONTEXT = Context(
    prec=_CALCULATION_PRECISION,
    rounding=ROUND_HALF_EVEN,
    Emin=-_CALCULATION_MAX_EXPONENT,
    Emax=_CALCULATION_MAX_EXPONENT,
)
_MANUAL_V1_LIMIT_KEYS = frozenset(
    {
        "aggregate_open_risk",
        "concurrent_manual_intents",
        "daily_loss",
        "drawdown",
        "futures_margin",
        "futures_notional",
        "leverage",
        "planned_loss",
        "spot_budget",
    }
)

type RiskLimitView = tuple[tuple[str, Decimal], ...]


class TradingEnvironment(StrEnum):
    """Closed venue environment shown in every preview."""

    TESTNET = "TESTNET"
    LIVE = "LIVE"


class TradingMode(StrEnum):
    """Closed authority mode shown in every preview."""

    MANUAL = "MANUAL"
    AUTOMATED = "AUTOMATED"


class PreviewError(ValueError):
    """Stable, secret-safe reason that preview creation failed closed."""


@dataclass(frozen=True, slots=True)
class Quote:
    """Best executable prices captured from one authoritative market snapshot."""

    best_ask: Decimal
    best_bid: Decimal
    captured_at: datetime


@dataclass(frozen=True, slots=True)
class PreviewContext:
    """Hashes of all state that makes an order preview authoritative."""

    metadata_hash: str
    risk_state_hash: str
    account_state_hash: str

    @property
    def context_hash(self) -> str:
        """Return a canonical, secret-safe binding of the three state hashes."""
        return _sha256(
            {
                "account_state_hash": self.account_state_hash,
                "metadata_hash": self.metadata_hash,
                "risk_state_hash": self.risk_state_hash,
            }
        )


@dataclass(frozen=True, slots=True)
class FuturesPreviewInputs:
    """Current-tier futures inputs required for conservative pre-trade risk."""

    maintenance_margin_rate: Decimal
    liquidation_price: Decimal
    mark_price: Decimal
    gap_stress_ratio: Decimal
    liquidation_buffer: Decimal
    funding_rate: Decimal
    trigger_basis: str


@dataclass(frozen=True, slots=True)
class PreviewRequest:
    """Complete immutable input for one manual order preview."""

    preview_id: str
    environment: TradingEnvironment
    mode: TradingMode
    market: MarketType
    direction: PositionDirection
    base_asset: str
    symbol: str
    masked_subaccount: str
    live_locked: bool
    live_epoch: int
    risk_policy_version: str
    risk_policy_hash: str
    limit_utilization: RiskLimitView
    limit_remaining: RiskLimitView
    budget: Decimal
    quantity_quantum: Decimal
    price_tick: Decimal
    quoted_entries: tuple[Decimal, ...]
    targets: tuple[Decimal, ...]
    stop_price: Decimal
    leverage: Decimal
    fee_rate: Decimal
    slippage_rate: Decimal
    current_price_condition: CurrentPriceCondition
    quote: Quote
    context: PreviewContext
    created_at: datetime
    futures: FuturesPreviewInputs | None
    futures_execution_terms: FuturesExecutionTerms | None = None


@dataclass(frozen=True, slots=True)
class OrderPreview:
    """Calculated preview bound to quote, policy, and authoritative account state."""

    preview_id: str
    environment: TradingEnvironment
    mode: TradingMode
    market: MarketType
    direction: PositionDirection
    base_asset: str
    symbol: str
    masked_subaccount: str
    live_locked: bool
    live_epoch: int
    risk_policy_version: str
    risk_policy_hash: str
    limit_utilization: RiskLimitView
    limit_remaining: RiskLimitView
    budget: Decimal
    quantity_quantum: Decimal
    price_tick: Decimal
    effective_entries: tuple[Decimal, ...]
    entry_amounts: tuple[Decimal, ...]
    venue_quantity_unit: VenueQuantityUnit
    venue_quantity_quantum: Decimal
    venue_entry_quantities: tuple[Decimal, ...]
    economic_base_entry_quantities: tuple[Decimal, ...]
    targets: tuple[Decimal, ...]
    venue_target_quantities: tuple[Decimal, ...]
    economic_base_target_quantities: tuple[Decimal, ...]
    futures_execution_terms: FuturesExecutionTerms | None
    quantity_residual_notional: Decimal
    stop_price: Decimal
    quote: Quote
    context: PreviewContext
    created_at: datetime
    expires_at: datetime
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
    liquidation_price: Decimal | None
    mark_price: Decimal | None
    liquidation_buffer: Decimal
    trigger_basis: str | None

    @property
    def context_hash(self) -> str:
        """Expose the state binding needed by confirmation persistence."""
        return self.context.context_hash

    @property
    def entry_quantities(self) -> tuple[Decimal, ...]:
        """Return economic base quantities for legacy read-only callers."""
        return self.economic_base_entry_quantities

    @property
    def target_quantities(self) -> tuple[Decimal, ...]:
        """Return economic base quantities for legacy read-only callers."""
        return self.economic_base_target_quantities

    @property
    def preview_hash(self) -> str:
        """Hash every material display, execution, risk, and authority value."""
        return _sha256(
            {
                "base_asset": self.base_asset,
                "budget": _decimal(self.budget),
                "context_hash": self.context_hash,
                "created_at": _timestamp(self.created_at),
                "direction": self.direction.value,
                "effective_entries": _decimals(self.effective_entries),
                "entry_amounts": _decimals(self.entry_amounts),
                "entry_quantities": _decimals(self.entry_quantities),
                "economic_base_entry_quantities": _decimals(
                    self.economic_base_entry_quantities
                ),
                "economic_base_target_quantities": _decimals(
                    self.economic_base_target_quantities
                ),
                "environment": self.environment.value,
                "estimated_fee": _decimal(self.estimated_fee),
                "estimated_funding": _decimal(self.estimated_funding),
                "estimated_slippage": _decimal(self.estimated_slippage),
                "expires_at": _timestamp(self.expires_at),
                "futures_maintenance_margin": _decimal_or_none(self.futures_maintenance_margin),
                "futures_margin": _decimal_or_none(self.futures_margin),
                "futures_execution_terms": _futures_execution_terms(
                    self.futures_execution_terms
                ),
                "gap_stressed_loss": _decimal(self.gap_stressed_loss),
                "leverage": _decimal(self.leverage),
                "limit_remaining": _limit_view(self.limit_remaining),
                "limit_utilization": _limit_view(self.limit_utilization),
                "liquidation_buffer": _decimal(self.liquidation_buffer),
                "liquidation_distance": _decimal_or_none(self.liquidation_distance),
                "liquidation_price": _decimal_or_none(self.liquidation_price),
                "live_epoch": self.live_epoch,
                "live_locked": self.live_locked,
                "market": self.market.value,
                "masked_subaccount": self.masked_subaccount,
                "mark_price": _decimal_or_none(self.mark_price),
                "mode": self.mode.value,
                "notional": _decimal(self.notional),
                "planned_loss": _decimal(self.planned_loss),
                "price_tick": _decimal(self.price_tick),
                "preview_id": self.preview_id,
                "quantity_quantum": _decimal(self.quantity_quantum),
                "quantity_residual_notional": _decimal(self.quantity_residual_notional),
                "quote": {
                    "best_ask": _decimal(self.quote.best_ask),
                    "best_bid": _decimal(self.quote.best_bid),
                    "captured_at": _timestamp(self.quote.captured_at),
                },
                "risk_policy_hash": self.risk_policy_hash,
                "risk_policy_version": self.risk_policy_version,
                "stop_price": _decimal(self.stop_price),
                "symbol": self.symbol,
                "target_quantities": _decimals(self.target_quantities),
                "targets": _decimals(self.targets),
                "trigger_basis": self.trigger_basis,
                "venue_entry_quantities": _decimals(self.venue_entry_quantities),
                "venue_quantity_quantum": _decimal(self.venue_quantity_quantum),
                "venue_quantity_unit": self.venue_quantity_unit.value,
                "venue_target_quantities": _decimals(self.venue_target_quantities),
            }
        )

    def to_canonical_bytes(self) -> bytes:
        """Serialize the exact preview through the shared sealed-envelope codec."""
        from money_pipe.execution.pre_send import _preview_mapping

        return json.dumps(
            {
                "preview": _preview_mapping(self),
                "schema": "ORDER_PREVIEW_V1",
            },
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def from_canonical_bytes(cls, value: bytes) -> "OrderPreview":
        """Strictly decode only the unique canonical representation."""
        from money_pipe.execution.pre_send import _mapping, _preview_from_mapping

        try:
            if type(value) is not bytes:
                raise TypeError
            decoded = json.loads(value.decode("utf-8"))
            root = _mapping(decoded)
            if set(root) != {"preview", "schema"}:
                raise ValueError
            if root["schema"] != "ORDER_PREVIEW_V1":
                raise ValueError
            preview = _preview_from_mapping(_mapping(root["preview"]))
            if preview.to_canonical_bytes() != value:
                raise ValueError
            return preview
        except Exception:
            raise PreviewError("canonical_preview_required") from None

    def to_risk_request(self, *, equity: Decimal) -> RiskRequest:
        """Translate the exact preview values into the MANUAL_V1 policy input."""
        return RiskRequest(
            symbol=self.symbol,
            base_asset=self.base_asset,
            market=self.market,
            direction=self.direction,
            equity=equity,
            planned_loss=self.planned_loss,
            spot_budget=self.budget if self.market is MarketType.SPOT else Decimal(0),
            futures_margin=self.futures_margin or Decimal(0),
            futures_notional=(self.notional if self.market is MarketType.PERPETUAL else Decimal(0)),
            leverage=self.leverage,
            gap_stressed_loss=self.gap_stressed_loss,
            stop_price=self.stop_price,
            liquidation_price=self.liquidation_price,
            mark_price=self.mark_price,
            liquidation_buffer=self.liquidation_buffer,
            trigger_basis=self.trigger_basis,
        )


def build_preview(request: PreviewRequest) -> OrderPreview:
    """Build a 60-second preview, rejecting stale, unsafe, or incomplete inputs."""
    try:
        return _build_preview(request)
    except DecimalException:
        raise PreviewError("decimal_calculation_failed") from None


def _build_preview(request: PreviewRequest) -> OrderPreview:
    """Calculate a preview while the public boundary normalizes Decimal failures."""
    _validate_request(request)
    if _quote_crosses_ladder(
        request.direction,
        request.quoted_entries,
        request.targets,
        request.stop_price,
        request.quote,
    ):
        raise PreviewError("current_price_crossed_ladder")
    effective_entries = _effective_entries(request)
    _validate_price_ladder(request, effective_entries)

    with localcontext(_PREVIEW_DECIMAL_CONTEXT):
        _validate_price_ticks(request, effective_entries)
        planned_notional = (
            request.budget * request.leverage
            if request.market is MarketType.PERPETUAL
            else request.budget
        )
        if request.market is MarketType.PERPETUAL:
            _validate_futures_safety(request, _require_futures(request))
        entry_amounts = _split_amount(planned_notional, len(effective_entries))
        try:
            if request.market is MarketType.PERPETUAL:
                terms = _require_futures_execution_terms(request)
                venue_quantity_unit = VenueQuantityUnit.CONTRACT
                venue_quantity_quantum = terms.contract_quantum
                venue_entry_quantities = tuple(
                    quantize_quantity(
                        (amount / price) / terms.quanto_multiplier,
                        terms.contract_quantum,
                    )
                    for amount, price in zip(
                        entry_amounts,
                        effective_entries,
                        strict=True,
                    )
                )
                _validate_contract_bounds(venue_entry_quantities, terms)
                economic_base_entry_quantities = tuple(
                    quantity * terms.quanto_multiplier
                    for quantity in venue_entry_quantities
                )
            else:
                terms = None
                venue_quantity_unit = VenueQuantityUnit.BASE_ASSET
                venue_quantity_quantum = request.quantity_quantum
                venue_entry_quantities = tuple(
                    quantize_quantity(amount / price, request.quantity_quantum)
                    for amount, price in zip(
                        entry_amounts,
                        effective_entries,
                        strict=True,
                    )
                )
                economic_base_entry_quantities = venue_entry_quantities
        except QuantizationError as error:
            raise PreviewError(error.code) from None
        venue_target_quantities = _target_quantities(
            sum(venue_entry_quantities, Decimal(0)),
            len(request.targets),
            venue_quantity_quantum,
        )
        if terms is None:
            economic_base_target_quantities = venue_target_quantities
        else:
            economic_base_target_quantities = tuple(
                quantity * terms.quanto_multiplier
                for quantity in venue_target_quantities
            )
        executed_notional = sum(
            (
                quantity * price
                for quantity, price in zip(
                    economic_base_entry_quantities,
                    effective_entries,
                    strict=True,
                )
            ),
            Decimal(0),
        )
        residual_notional = planned_notional - executed_notional
        notional = executed_notional
        estimated_fee = notional * request.fee_rate
        estimated_slippage = notional * request.slippage_rate
        estimated_funding = Decimal(0)
        if request.market is MarketType.PERPETUAL:
            estimated_funding = notional * _require_futures(request).funding_rate
        known_costs = estimated_fee + estimated_slippage + estimated_funding
        price_loss = sum(
            (
                quantity * abs(price - request.stop_price)
                for quantity, price in zip(
                    economic_base_entry_quantities,
                    effective_entries,
                    strict=True,
                )
            ),
            Decimal(0),
        )
        planned_loss = price_loss + known_costs

        futures_margin: Decimal | None = None
        maintenance_margin: Decimal | None = None
        liquidation_distance: Decimal | None = None
        liquidation_price: Decimal | None = None
        mark_price: Decimal | None = None
        liquidation_buffer = Decimal(0)
        trigger_basis: str | None = None
        gap_stressed_loss = planned_loss
        if request.market is MarketType.PERPETUAL:
            futures = _require_futures(request)
            futures_margin = notional / request.leverage
            maintenance_margin = notional * futures.maintenance_margin_rate
            liquidation_distance = _liquidation_distance(request.direction, futures)
            liquidation_price = futures.liquidation_price
            mark_price = futures.mark_price
            liquidation_buffer = futures.liquidation_buffer
            trigger_basis = futures.trigger_basis
            raw_gap_loss = sum(
                (
                    quantity * price * futures.gap_stress_ratio
                    for quantity, price in zip(
                        economic_base_entry_quantities,
                        effective_entries,
                        strict=True,
                    )
                ),
                Decimal(0),
            )
            gap_stressed_loss = max(planned_loss, raw_gap_loss + known_costs)

    return OrderPreview(
        preview_id=request.preview_id,
        environment=request.environment,
        mode=request.mode,
        market=request.market,
        direction=request.direction,
        base_asset=request.base_asset,
        symbol=request.symbol,
        masked_subaccount=request.masked_subaccount,
        live_locked=request.live_locked,
        live_epoch=request.live_epoch,
        risk_policy_version=request.risk_policy_version,
        risk_policy_hash=request.risk_policy_hash,
        limit_utilization=_normalize_limit_view(request.limit_utilization),
        limit_remaining=_normalize_limit_view(request.limit_remaining),
        budget=request.budget,
        quantity_quantum=request.quantity_quantum,
        price_tick=request.price_tick,
        effective_entries=effective_entries,
        entry_amounts=entry_amounts,
        venue_quantity_unit=venue_quantity_unit,
        venue_quantity_quantum=venue_quantity_quantum,
        venue_entry_quantities=venue_entry_quantities,
        economic_base_entry_quantities=economic_base_entry_quantities,
        targets=request.targets,
        venue_target_quantities=venue_target_quantities,
        economic_base_target_quantities=economic_base_target_quantities,
        futures_execution_terms=terms,
        quantity_residual_notional=residual_notional,
        stop_price=request.stop_price,
        quote=request.quote,
        context=request.context,
        created_at=request.created_at,
        expires_at=request.created_at + _PREVIEW_TTL,
        estimated_fee=estimated_fee,
        estimated_slippage=estimated_slippage,
        estimated_funding=estimated_funding,
        planned_loss=planned_loss,
        gap_stressed_loss=gap_stressed_loss,
        leverage=request.leverage,
        notional=notional,
        futures_margin=futures_margin,
        futures_maintenance_margin=maintenance_margin,
        liquidation_distance=liquidation_distance,
        liquidation_price=liquidation_price,
        mark_price=mark_price,
        liquidation_buffer=liquidation_buffer,
        trigger_basis=trigger_basis,
    )


def quote_is_fresh(
    quote: Quote,
    now: datetime,
    *,
    not_before: datetime | None = None,
) -> bool:
    """Return whether quote values and UTC chronology are currently valid."""
    return quote_validation_error(quote, now, not_before=not_before) is None


def quote_validation_error(
    quote: Quote,
    now: datetime,
    *,
    not_before: datetime | None = None,
) -> str | None:
    """Return a closed validation code without reflecting malformed quote data."""
    try:
        _validate_quote(quote, now, not_before=not_before)
    except PreviewError as error:
        return str(error)
    return None


def adverse_price_exceeded(preview: OrderPreview, current_quote: Quote) -> bool:
    """Detect the strict 0.5% adverse-price invalidation boundary."""
    try:
        with localcontext(_PREVIEW_DECIMAL_CONTEXT):
            if preview.direction is PositionDirection.LONG:
                movement = current_quote.best_ask / preview.quote.best_ask - Decimal(1)
            else:
                movement = Decimal(1) - current_quote.best_bid / preview.quote.best_bid
            return movement > Decimal("0.005")
    except DecimalException:
        return True


def price_ladder_crossed(preview: OrderPreview, current_quote: Quote) -> bool:
    """Detect whether an executable quote crossed a pending entry, stop, or target."""
    return _quote_crosses_ladder(
        preview.direction,
        preview.effective_entries,
        preview.targets,
        preview.stop_price,
        current_quote,
    )


def preview_price_ladder_valid(preview: OrderPreview) -> bool:
    """Recheck the immutable directional ladder before consuming confirmation."""
    if preview.direction is PositionDirection.LONG:
        return (
            _strictly_descending(preview.effective_entries)
            and _strictly_ascending(preview.targets)
            and preview.effective_entries[-1] > preview.stop_price
            and preview.targets[0] > preview.effective_entries[0]
        )
    return (
        _strictly_ascending(preview.effective_entries)
        and _strictly_descending(preview.targets)
        and preview.effective_entries[-1] < preview.stop_price
        and preview.targets[0] < preview.effective_entries[0]
    )


def _validate_request(request: PreviewRequest) -> None:
    _require_utc(request.created_at)
    _validate_quote(request.quote, request.created_at)
    if not isinstance(request.environment, TradingEnvironment):
        raise PreviewError("environment_required")
    if not isinstance(request.mode, TradingMode):
        raise PreviewError("trading_mode_required")
    if not isinstance(request.market, MarketType) or not isinstance(
        request.direction, PositionDirection
    ):
        raise PreviewError("market_and_direction_required")
    if not isinstance(request.current_price_condition, CurrentPriceCondition):
        raise PreviewError("current_price_condition_required")
    required_text = (
        request.preview_id,
        request.base_asset,
        request.symbol,
        request.masked_subaccount,
        request.risk_policy_version,
        request.risk_policy_hash,
        request.context.metadata_hash,
        request.context.risk_state_hash,
        request.context.account_state_hash,
    )
    if any(not isinstance(value, str) or not value for value in required_text):
        raise PreviewError("preview_identity_and_state_required")
    if not isinstance(request.live_locked, bool):
        raise PreviewError("live_lock_required")
    if isinstance(request.live_epoch, bool) or not isinstance(request.live_epoch, int):
        raise PreviewError("live_epoch_required")
    if request.live_epoch < 0:
        raise PreviewError("live_epoch_required")
    numeric = (
        request.budget,
        request.quantity_quantum,
        request.price_tick,
        request.stop_price,
        request.leverage,
        request.fee_rate,
        request.slippage_rate,
        *request.quoted_entries,
        *request.targets,
    )
    if any(not _finite_decimal(value) for value in numeric):
        raise PreviewError("finite_decimal_required")
    if any(not _decimal_magnitude_supported(value) for value in numeric):
        raise PreviewError("decimal_magnitude_out_of_range")
    if any(not _decimal_precision_supported(value) for value in numeric):
        raise PreviewError("decimal_precision_out_of_range")
    if (
        request.budget <= 0
        or request.leverage <= 0
        or request.quantity_quantum <= 0
        or request.price_tick <= 0
    ):
        raise PreviewError("positive_budget_leverage_and_quantum_required")
    if request.fee_rate < 0 or request.slippage_rate < 0:
        raise PreviewError("nonnegative_cost_rate_required")
    if not request.quoted_entries or not request.targets or request.stop_price <= 0:
        raise PreviewError("price_ladder_required")
    _validate_limit_view(request.limit_utilization)
    _validate_limit_view(request.limit_remaining)
    if request.market is MarketType.PERPETUAL:
        _validate_futures(_require_futures(request))
        _validate_futures_execution_terms(
            request,
            _require_futures_execution_terms(request),
        )
    else:
        if request.direction is not PositionDirection.LONG:
            raise PreviewError("spot_long_only")
        if request.leverage != Decimal(1):
            raise PreviewError("spot_leverage_one_required")
        if request.futures is not None:
            raise PreviewError("spot_futures_inputs_forbidden")
        if request.futures_execution_terms is not None:
            raise PreviewError("spot_futures_execution_terms_forbidden")


def _validate_limit_view(values: RiskLimitView) -> None:
    names = tuple(name for name, _ in values)
    if (
        any(not isinstance(name, str) or not name for name in names)
        or len(names) != len(_MANUAL_V1_LIMIT_KEYS)
        or frozenset(names) != _MANUAL_V1_LIMIT_KEYS
    ):
        raise PreviewError("manual_v1_limit_keys_required")
    if any(not _finite_decimal(value) for _, value in values):
        raise PreviewError("finite_decimal_required")
    if any(not _decimal_magnitude_supported(value) for _, value in values):
        raise PreviewError("decimal_magnitude_out_of_range")
    if any(not _decimal_precision_supported(value) for _, value in values):
        raise PreviewError("decimal_precision_out_of_range")


def _validate_futures(futures: FuturesPreviewInputs) -> None:
    numeric = (
        futures.maintenance_margin_rate,
        futures.liquidation_price,
        futures.mark_price,
        futures.gap_stress_ratio,
        futures.liquidation_buffer,
        futures.funding_rate,
    )
    if any(not _finite_decimal(value) for value in numeric):
        raise PreviewError("finite_decimal_required")
    if any(not _decimal_magnitude_supported(value) for value in numeric):
        raise PreviewError("decimal_magnitude_out_of_range")
    if any(not _decimal_precision_supported(value) for value in numeric):
        raise PreviewError("decimal_precision_out_of_range")
    if (
        futures.maintenance_margin_rate < 0
        or futures.gap_stress_ratio < 0
        or futures.liquidation_buffer < 0
        or futures.funding_rate < 0
    ):
        raise PreviewError("nonnegative_futures_rate_required")
    if futures.liquidation_price <= 0 or futures.mark_price <= 0:
        raise PreviewError("positive_liquidation_and_mark_price_required")
    if futures.trigger_basis != "MARK_PRICE":
        raise PreviewError("mark_price_trigger_required")


def _validate_futures_execution_terms(
    request: PreviewRequest,
    terms: FuturesExecutionTerms,
) -> None:
    numeric = (
        terms.quanto_multiplier,
        terms.contract_quantum,
        terms.contract_min,
        terms.contract_max,
        terms.price_tick,
    )
    if any(not _finite_decimal(value) for value in numeric):
        raise PreviewError("finite_decimal_required")
    if any(not _decimal_magnitude_supported(value) for value in numeric):
        raise PreviewError("decimal_magnitude_out_of_range")
    if any(not _decimal_precision_supported(value) for value in numeric):
        raise PreviewError("decimal_precision_out_of_range")
    if (
        terms.quanto_multiplier <= 0
        or terms.contract_quantum <= 0
        or terms.contract_min <= 0
        or terms.contract_max < terms.contract_min
        or terms.price_tick <= 0
    ):
        raise PreviewError("futures_execution_terms_invalid")
    if (
        not terms.symbol
        or not terms.metadata_hash
        or terms.symbol != request.symbol
        or terms.metadata_hash != request.context.metadata_hash
        or terms.contract_quantum != request.quantity_quantum
        or terms.price_tick != request.price_tick
    ):
        raise PreviewError("futures_execution_terms_mismatch")


def _validate_contract_bounds(
    quantities: tuple[Decimal, ...],
    terms: FuturesExecutionTerms,
) -> None:
    if any(
        quantity < terms.contract_min or quantity > terms.contract_max
        for quantity in quantities
    ):
        raise PreviewError("futures_contract_size_out_of_bounds")


def _validate_futures_safety(
    request: PreviewRequest,
    futures: FuturesPreviewInputs,
) -> None:
    if request.direction is PositionDirection.LONG:
        direction_valid = futures.liquidation_price < futures.mark_price
        boundary = futures.liquidation_price * (Decimal(1) + futures.liquidation_buffer)
        buffer_valid = request.stop_price > boundary
    else:
        direction_valid = futures.liquidation_price > futures.mark_price
        boundary = futures.liquidation_price * (Decimal(1) - futures.liquidation_buffer)
        buffer_valid = request.stop_price < boundary
    if not direction_valid:
        raise PreviewError("liquidation_direction_invalid")
    if not buffer_valid:
        raise PreviewError("liquidation_buffer")


def _validate_quote(
    quote: Quote,
    now: datetime,
    *,
    not_before: datetime | None = None,
) -> None:
    _require_utc(now)
    _require_utc(quote.captured_at)
    if not _finite_decimal(quote.best_ask) or not _finite_decimal(quote.best_bid):
        raise PreviewError("invalid_quote")
    if not _decimal_magnitude_supported(quote.best_ask) or not _decimal_magnitude_supported(
        quote.best_bid
    ):
        raise PreviewError("invalid_quote")
    if not _decimal_precision_supported(quote.best_ask) or not _decimal_precision_supported(
        quote.best_bid
    ):
        raise PreviewError("invalid_quote")
    if quote.best_ask <= 0 or quote.best_bid <= 0:
        raise PreviewError("invalid_quote")
    if quote.best_bid > quote.best_ask:
        raise PreviewError("crossed_order_book")
    if not_before is not None:
        _require_utc(not_before)
        if quote.captured_at < not_before:
            raise PreviewError("quote_time_regression")
    age = now - quote.captured_at
    if age < timedelta(0):
        raise PreviewError("quote_time_regression")
    if age > _QUOTE_MAX_AGE:
        raise PreviewError("quote_stale")


def _effective_entries(request: PreviewRequest) -> tuple[Decimal, ...]:
    if request.current_price_condition is CurrentPriceCondition.QUOTED_ONLY:
        return request.quoted_entries
    if request.direction is PositionDirection.LONG:
        return tuple(min(price, request.quote.best_ask) for price in request.quoted_entries)
    return tuple(max(price, request.quote.best_bid) for price in request.quoted_entries)


def _validate_price_ladder(request: PreviewRequest, entries: tuple[Decimal, ...]) -> None:
    if request.direction is PositionDirection.LONG:
        ordered_entries = _strictly_descending(entries)
        targets_ordered = _strictly_ascending(request.targets)
        stop_valid = entries[-1] > request.stop_price
        targets_valid = request.targets[0] > entries[0]
    else:
        ordered_entries = _strictly_ascending(entries)
        targets_ordered = _strictly_descending(request.targets)
        stop_valid = entries[-1] < request.stop_price
        targets_valid = request.targets[0] < entries[0]
    if not (ordered_entries and targets_ordered and stop_valid and targets_valid):
        raise PreviewError("price_ladder_invalid")


def _quote_crosses_ladder(
    direction: PositionDirection,
    entries: tuple[Decimal, ...],
    targets: tuple[Decimal, ...],
    stop_price: Decimal,
    quote: Quote,
) -> bool:
    if direction is PositionDirection.LONG:
        crossed_next = len(entries) > 1 and quote.best_ask <= entries[1]
        return crossed_next or quote.best_ask <= stop_price or quote.best_ask >= targets[0]
    crossed_next = len(entries) > 1 and quote.best_bid >= entries[1]
    return crossed_next or quote.best_bid >= stop_price or quote.best_bid <= targets[0]


def _validate_price_ticks(
    request: PreviewRequest,
    effective_entries: tuple[Decimal, ...],
) -> None:
    order_prices = (
        *request.quoted_entries,
        *effective_entries,
        *request.targets,
        request.stop_price,
    )
    if any(not (price % request.price_tick).is_zero() for price in order_prices):
        raise PreviewError("price_tick_alignment_required")


def _split_amount(total: Decimal, count: int) -> tuple[Decimal, ...]:
    amount = total / Decimal(count)
    return (amount,) * (count - 1) + (total - amount * Decimal(count - 1),)


def _target_quantities(total: Decimal, count: int, quantum: Decimal) -> tuple[Decimal, ...]:
    try:
        allocated = quantize_quantity(total / Decimal(count), quantum)
    except QuantizationError as error:
        raise PreviewError(error.code) from None
    final = total - allocated * Decimal(count - 1)
    if final <= 0:
        raise PreviewError("dust_quantity")
    return (allocated,) * (count - 1) + (final,)


def _require_futures(request: PreviewRequest) -> FuturesPreviewInputs:
    if request.futures is None:
        raise PreviewError("futures_inputs_required")
    return request.futures


def _require_futures_execution_terms(
    request: PreviewRequest,
) -> FuturesExecutionTerms:
    if not isinstance(request.futures_execution_terms, FuturesExecutionTerms):
        raise PreviewError("futures_execution_terms_required")
    return request.futures_execution_terms


def _liquidation_distance(direction: PositionDirection, futures: FuturesPreviewInputs) -> Decimal:
    if direction is PositionDirection.LONG:
        return (futures.mark_price - futures.liquidation_price) / futures.mark_price
    return (futures.liquidation_price - futures.mark_price) / futures.mark_price


def _strictly_descending(values: tuple[Decimal, ...]) -> bool:
    return all(left > right for left, right in _pairs(values))


def _strictly_ascending(values: tuple[Decimal, ...]) -> bool:
    return all(left < right for left, right in _pairs(values))


def _pairs(values: tuple[Decimal, ...]) -> tuple[tuple[Decimal, Decimal], ...]:
    return tuple((values[index], values[index + 1]) for index in range(len(values) - 1))


def _normalize_limit_view(values: RiskLimitView) -> RiskLimitView:
    return tuple(sorted(values, key=lambda item: item[0]))


def _finite_decimal(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def _decimal_magnitude_supported(value: object) -> bool:
    return (
        isinstance(value, Decimal)
        and value.is_finite()
        and (value.is_zero() or abs(value.adjusted()) <= _MAX_INPUT_ADJUSTED_EXPONENT)
    )


def _decimal_precision_supported(value: object) -> bool:
    if not isinstance(value, Decimal) or not value.is_finite():
        return False
    if value.is_zero():
        return True
    digits = value.as_tuple().digits
    significant_end = len(digits)
    while significant_end > 0 and digits[significant_end - 1] == 0:
        significant_end -= 1
    return significant_end <= _MAX_INPUT_SIGNIFICANT_DIGITS


def _require_utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except UtcDatetimeError, AttributeError, TypeError:
        raise PreviewError("utc_datetime_required") from None


def _decimal(value: Decimal) -> str:
    return canonical_decimal_text(value)


def _decimals(values: tuple[Decimal, ...]) -> list[str]:
    return [_decimal(value) for value in values]


def _decimal_or_none(value: Decimal | None) -> str | None:
    return None if value is None else _decimal(value)


def _limit_view(values: RiskLimitView) -> list[list[str]]:
    return [[name, _decimal(value)] for name, value in values]


def _futures_execution_terms(
    value: FuturesExecutionTerms | None,
) -> dict[str, str] | None:
    if value is None:
        return None
    return {
        "contract_max": _decimal(value.contract_max),
        "contract_min": _decimal(value.contract_min),
        "contract_quantum": _decimal(value.contract_quantum),
        "metadata_hash": value.metadata_hash,
        "price_tick": _decimal(value.price_tick),
        "quanto_multiplier": _decimal(value.quanto_multiplier),
        "symbol": value.symbol,
    }


def _timestamp(value: datetime) -> str:
    ensure_utc(value)
    return value.isoformat().replace("+00:00", "Z")


def _sha256(value: object) -> str:
    canonical = json.dumps(value, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"
