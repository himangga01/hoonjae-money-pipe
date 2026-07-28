"""Fail-closed Gate market selection, sizing, and close-order construction."""

import hashlib
import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from money_pipe.config import Environment
from money_pipe.domain.enums import OrderSide, PositionDirection, SubmissionAction
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.domain.values import (
    quantize_entry_price,
    quantize_quantity,
    quantize_stop_trigger,
)
from money_pipe.exchange.gate.models import (
    DecimalSizeCapabilityAttestation,
    DecimalSizeCapabilityProvenance,
    FencedPositionSnapshot,
    FuturesContract,
    FuturesRiskTier,
    GateContractError,
    PerpetualReadback,
    ReduceOnlyOrder,
    SpotMarket,
    SpotOrder,
)
from money_pipe.execution.identity import (
    LogicalSubmissionIdentity,
    canonical_submission_bytes,
    logical_client_text,
)

_CLIENT_TEXT = re.compile(r"t-h1[a-z2-7]{26}\Z")
_HASHED_ACCOUNT = re.compile(r"sha256:[0-9a-f]{64}\Z")
_MAX_POSITION_AGE = timedelta(seconds=10)


class GateMarketError(GateContractError):
    """Safe metadata/order rejection with no venue payload reflection."""


def select_spot(payloads: Iterable[object], symbol: str) -> SpotMarket:
    """Select one exact, tradable spot pair whose quote currency is USDT."""
    selected: Mapping[str, object] | None = None
    for payload in payloads:
        candidate = _mapping(payload)
        if candidate.get("id") == symbol:
            if selected is not None:
                raise GateMarketError("ambiguous_spot_metadata")
            selected = candidate
    if selected is None:
        raise GateMarketError("exact_spot_not_found")
    if selected.get("quote") != "USDT":
        raise GateMarketError("usdt_quote_required")
    base = selected.get("base")
    if (
        not isinstance(base, str)
        or not base
        or symbol != f"{base}_USDT"
        or selected.get("trade_status") != "tradable"
    ):
        raise GateMarketError("spot_market_rejected")
    return SpotMarket(
        symbol=symbol,
        base=base,
        quote="USDT",
        min_base_amount=_positive_decimal(selected, "min_base_amount"),
        min_quote_amount=_positive_decimal(selected, "min_quote_amount"),
        max_base_amount=_positive_decimal(selected, "max_base_amount"),
        max_quote_amount=_positive_decimal(selected, "max_quote_amount"),
        amount_precision=_nonnegative_integer(selected, "amount_precision"),
        price_precision=_nonnegative_integer(selected, "precision"),
    )


def select_perpetual(
    payloads: Iterable[object],
    symbol: str,
    *,
    settle: str,
) -> FuturesContract:
    """Select only the exact USDT direct perpetual returned by Gate metadata."""
    if settle != "USDT":
        raise GateMarketError("usdt_settle_required")
    if not symbol.endswith("_USDT"):
        raise GateMarketError("usdt_contract_required")
    selected: Mapping[str, object] | None = None
    for payload in payloads:
        candidate = _mapping(payload)
        if candidate.get("name") == symbol:
            if selected is not None:
                raise GateMarketError("ambiguous_contract_metadata")
            selected = candidate
    if selected is None:
        raise GateMarketError("exact_contract_not_found")
    if (
        selected.get("type") != "direct"
        or selected.get("status") != "trading"
        or selected.get("in_delisting") is not False
        or selected.get("market") == "delivery"
    ):
        raise GateMarketError("perpetual_contract_rejected")
    enable_decimal = selected.get("enable_decimal")
    if not isinstance(enable_decimal, bool):
        raise GateMarketError("enable_decimal_required")
    return FuturesContract(
        name=symbol,
        contract_type="direct",
        status="trading",
        in_delisting=False,
        quanto_multiplier=_positive_decimal(selected, "quanto_multiplier"),
        price_tick=_positive_decimal(selected, "order_price_round"),
        size_min=_positive_decimal(selected, "order_size_min"),
        size_max=_positive_decimal(selected, "order_size_max"),
        enable_decimal=enable_decimal,
        leverage_min=_positive_decimal(selected, "leverage_min"),
        leverage_max=_positive_decimal(selected, "leverage_max"),
    )


def resolve_futures_execution_terms(
    metadata: FuturesContract,
    *,
    metadata_hash: str,
    environment: Environment,
    hashed_account: str,
    now: datetime,
    size_capability: DecimalSizeCapabilityAttestation | None,
) -> FuturesExecutionTerms:
    """Bind authoritative Gate contract metadata to one execution quantity unit."""
    if (
        not isinstance(metadata, FuturesContract)
        or not isinstance(metadata_hash, str)
        or not metadata_hash
    ):
        raise GateMarketError("futures_execution_metadata_required")
    if (
        environment is not Environment.TESTNET
        or not isinstance(hashed_account, str)
        or _HASHED_ACCOUNT.fullmatch(hashed_account) is None
        or not isinstance(now, datetime)
        or now.utcoffset() != timedelta(0)
    ):
        raise GateMarketError("testnet_sizing_context_required")
    values = (
        metadata.quanto_multiplier,
        metadata.price_tick,
        metadata.size_min,
        metadata.size_max,
    )
    if (
        any(not isinstance(value, Decimal) or not value.is_finite() for value in values)
        or metadata.quanto_multiplier <= 0
        or metadata.price_tick <= 0
        or metadata.size_min <= 0
        or metadata.size_max < metadata.size_min
    ):
        raise GateMarketError("futures_execution_metadata_rejected")
    if metadata.enable_decimal:
        if not _valid_size_capability(
            size_capability,
            metadata=metadata,
            environment=environment,
            hashed_account=hashed_account,
            now=now,
        ):
            raise GateMarketError("UNSUPPORTED_SIZE_QUANTUM_CAPABILITY")
        assert size_capability is not None
        contract_quantum = size_capability.size_quantum
    else:
        contract_quantum = Decimal(1)
    return FuturesExecutionTerms(
        symbol=metadata.name,
        metadata_hash=metadata_hash,
        quanto_multiplier=metadata.quanto_multiplier,
        contract_quantum=contract_quantum,
        contract_min=metadata.size_min,
        contract_max=metadata.size_max,
        price_tick=metadata.price_tick,
    )


def parse_risk_tiers(payloads: Iterable[object]) -> tuple[FuturesRiskTier, ...]:
    """Parse the complete Gate risk tier response using Decimal values."""
    tiers: list[FuturesRiskTier] = []
    for payload in payloads:
        item = _mapping(payload)
        tier = item.get("tier")
        if isinstance(tier, bool) or not isinstance(tier, int) or tier <= 0:
            raise GateMarketError("positive_risk_tier_required")
        tiers.append(
            FuturesRiskTier(
                tier=tier,
                risk_limit=_positive_decimal(item, "risk_limit"),
                leverage_max=_positive_decimal(item, "leverage_max"),
                maintenance_rate=_positive_decimal(item, "maintenance_rate"),
            )
        )
    if not tiers:
        raise GateMarketError("risk_tiers_required")
    if [item.tier for item in tiers] != sorted({item.tier for item in tiers}):
        raise GateMarketError("ordered_unique_risk_tiers_required")
    return tuple(tiers)


def parse_perpetual_readback(
    payload: object,
    tiers: tuple[FuturesRiskTier, ...],
) -> PerpetualReadback:
    """Read only fields documented by Gate's Position schema."""
    item = _mapping(payload)
    contract = item.get("contract")
    if not isinstance(contract, str) or not contract:
        raise GateMarketError("readback_contract_required")
    if item.get("pos_margin_mode") != "isolated":
        raise GateMarketError("isolated_readback_required")
    leverage_field = "lever" if "lever" in item else "leverage"
    leverage = _positive_decimal(item, leverage_field)
    risk_limit = _positive_decimal(item, "risk_limit")
    matched = [tier for tier in tiers if tier.risk_limit == risk_limit]
    if len(matched) != 1:
        raise GateMarketError("current_risk_tier_required")
    tier = matched[0]
    observed_max = _positive_decimal(item, "leverage_max")
    if observed_max != tier.leverage_max:
        raise GateMarketError("risk_tier_readback_mismatch")
    return PerpetualReadback(
        contract=contract,
        leverage=leverage,
        risk_limit=risk_limit,
        risk_tier_max_leverage=tier.leverage_max,
        margin_mode="isolated",
    )


def resolve_leverage(
    leverage_range: tuple[Decimal, Decimal],
    *,
    metadata: FuturesContract,
    current: PerpetualReadback,
    risk_policy_max: Decimal,
) -> Decimal:
    """Choose the lower bound only; reject invalid/out-of-range values without clamping."""
    lower, upper = leverage_range
    values = (lower, upper, risk_policy_max)
    if any(not isinstance(value, Decimal) or not value.is_finite() for value in values):
        raise GateMarketError("leverage_range_rejected")
    if lower <= 0 or lower > upper or risk_policy_max <= 0:
        raise GateMarketError("leverage_range_rejected")
    maximum = min(metadata.leverage_max, current.risk_tier_max_leverage, risk_policy_max)
    if lower < metadata.leverage_min or lower > maximum:
        raise GateMarketError("leverage_range_rejected")
    return lower


def quantize_contract_size(
    value: Decimal,
    metadata: FuturesContract,
    *,
    environment: Environment,
    hashed_account: str,
    now: datetime,
    size_capability: DecimalSizeCapabilityAttestation | None,
    max_base_exposure: Decimal,
    price: Decimal,
    fee_rate: Decimal,
    max_usdt_all_in: Decimal,
) -> Decimal:
    """Round size only with bound evidence and mandatory base/quote risk budgets."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise GateMarketError("quantity_rejected")
    if (
        environment is not Environment.TESTNET
        or not isinstance(hashed_account, str)
        or _HASHED_ACCOUNT.fullmatch(hashed_account) is None
        or not isinstance(now, datetime)
        or now.utcoffset() != timedelta(0)
    ):
        raise GateMarketError("testnet_sizing_context_required")
    if metadata.enable_decimal:
        if not isinstance(
            size_capability,
            DecimalSizeCapabilityAttestation,
        ) or not _valid_size_capability(
            size_capability,
            metadata=metadata,
            environment=environment,
            hashed_account=hashed_account,
            now=now,
        ):
            raise GateMarketError("UNSUPPORTED_SIZE_QUANTUM_CAPABILITY")
        quantum = size_capability.size_quantum
    else:
        quantum = Decimal(1)
    try:
        quantity = quantize_quantity(value, quantum)
    except ValueError as exc:
        if str(exc) == "dust_quantity":
            raise GateMarketError("dust_quantity") from None
        raise GateMarketError("quantity_rejected") from None
    magnitude = abs(quantity)
    if magnitude < metadata.size_min:
        raise GateMarketError("dust_quantity")
    if magnitude > metadata.size_max:
        raise GateMarketError("quantity_out_of_bounds")
    if (
        not isinstance(max_base_exposure, Decimal)
        or not max_base_exposure.is_finite()
        or max_base_exposure <= 0
    ):
        raise GateMarketError("positive_base_exposure_budget_required")
    base_exposure = magnitude * metadata.quanto_multiplier
    if base_exposure > max_base_exposure:
        raise GateMarketError("base_exposure_budget_exceeded")
    if (
        not isinstance(price, Decimal)
        or not price.is_finite()
        or price <= 0
        or not isinstance(fee_rate, Decimal)
        or not fee_rate.is_finite()
        or fee_rate < 0
        or not isinstance(max_usdt_all_in, Decimal)
        or not max_usdt_all_in.is_finite()
        or max_usdt_all_in <= 0
    ):
        raise GateMarketError("valid_usdt_all_in_budget_required")
    if base_exposure * price * (Decimal(1) + fee_rate) > max_usdt_all_in:
        raise GateMarketError("usdt_all_in_budget_exceeded")
    return quantity


def decimal_size_capability_hash(
    *,
    contract: str,
    environment: Environment,
    hashed_account: str,
    observed_at: datetime,
    expires_at: datetime,
    size_quantum: Decimal,
    provenance: DecimalSizeCapabilityProvenance,
) -> str:
    """Hash the complete decimal-size capability context for tamper detection."""
    try:
        canonical = "|".join(
            (
                "gate-size-quantum-v1",
                contract,
                environment.value,
                hashed_account,
                observed_at.isoformat(),
                expires_at.isoformat(),
                _decimal_text(size_quantum),
                provenance.value,
            )
        ).encode("utf-8")
    except AttributeError, TypeError, UnicodeError, ValueError:
        raise GateMarketError("valid_size_capability_evidence_required") from None
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def _valid_size_capability(
    capability: DecimalSizeCapabilityAttestation | None,
    *,
    metadata: FuturesContract,
    environment: Environment,
    hashed_account: str,
    now: datetime,
) -> bool:
    if not isinstance(capability, DecimalSizeCapabilityAttestation):
        return False
    if (
        capability.contract != metadata.name
        or capability.environment is not environment
        or capability.environment is not Environment.TESTNET
        or capability.hashed_account != hashed_account
        or _HASHED_ACCOUNT.fullmatch(capability.hashed_account) is None
        or not isinstance(capability.observed_at, datetime)
        or not isinstance(capability.expires_at, datetime)
        or capability.observed_at.utcoffset() != timedelta(0)
        or capability.expires_at.utcoffset() != timedelta(0)
        or capability.observed_at > now
        or capability.expires_at <= now
        or not isinstance(capability.size_quantum, Decimal)
        or not capability.size_quantum.is_finite()
        or capability.size_quantum <= 0
        or capability.provenance is not DecimalSizeCapabilityProvenance.GATE_TESTNET_VERIFIED
    ):
        return False
    try:
        expected_hash = decimal_size_capability_hash(
            contract=capability.contract,
            environment=capability.environment,
            hashed_account=capability.hashed_account,
            observed_at=capability.observed_at,
            expires_at=capability.expires_at,
            size_quantum=capability.size_quantum,
            provenance=capability.provenance,
        )
    except GateMarketError:
        return False
    return capability.evidence_hash == expected_hash


def build_spot_order(
    *,
    market: SpotMarket,
    side: OrderSide,
    amount: Decimal,
    price: Decimal,
    fee_rate: Decimal,
    max_usdt_all_in: Decimal,
) -> SpotOrder:
    """Quantize a spot order and enforce venue bounds plus all-in USDT risk."""
    if not isinstance(market, SpotMarket) or not isinstance(side, OrderSide):
        raise GateMarketError("spot_order_context_required")
    values = (amount, price, fee_rate, max_usdt_all_in)
    if any(not isinstance(value, Decimal) or not value.is_finite() for value in values):
        raise GateMarketError("valid_spot_order_decimal_required")
    if amount <= 0 or price <= 0 or fee_rate < 0 or max_usdt_all_in <= 0:
        raise GateMarketError("valid_spot_order_decimal_required")
    amount_quantum = Decimal(1).scaleb(-market.amount_precision)
    price_quantum = Decimal(1).scaleb(-market.price_precision)
    try:
        rounded_amount = quantize_quantity(amount, amount_quantum)
        rounded_price = quantize_entry_price(price, price_quantum, side)
    except ValueError as exc:
        if str(exc) == "dust_quantity":
            raise GateMarketError("dust_quantity") from None
        raise GateMarketError("spot_order_quantization_rejected") from None
    if rounded_amount < market.min_base_amount:
        raise GateMarketError("dust_quantity")
    if rounded_amount > market.max_base_amount:
        raise GateMarketError("spot_base_amount_out_of_bounds")
    gross_quote = rounded_amount * rounded_price
    if gross_quote < market.min_quote_amount:
        raise GateMarketError("dust_quantity")
    if gross_quote > market.max_quote_amount:
        raise GateMarketError("spot_quote_amount_out_of_bounds")
    fee_quote = gross_quote * fee_rate
    all_in_quote = gross_quote + fee_quote
    if all_in_quote > max_usdt_all_in:
        raise GateMarketError("usdt_all_in_budget_exceeded")
    return SpotOrder(
        symbol=market.symbol,
        side=side.value,
        amount=rounded_amount,
        price=rounded_price,
        gross_quote=gross_quote,
        fee_quote=fee_quote,
        all_in_quote=all_in_quote,
    )


def quantize_entry(price: Decimal, metadata: FuturesContract, side: OrderSide) -> Decimal:
    """Round an entry without chasing using fresh contract tick metadata."""
    return quantize_entry_price(price, metadata.price_tick, side)


def quantize_stop(
    trigger: Decimal,
    metadata: FuturesContract,
    direction: PositionDirection,
) -> Decimal:
    """Round a stop toward earlier protection using fresh tick metadata."""
    return quantize_stop_trigger(trigger, metadata.price_tick, direction)


def validate_ordinary_client_text(
    client_text: str,
    identity: LogicalSubmissionIdentity,
) -> str:
    """Accept only the exact t-h1 Base32 mapping for the supplied logical identity."""
    if not isinstance(client_text, str) or _CLIENT_TEXT.fullmatch(client_text) is None:
        raise GateMarketError("logical_client_text_format_required")
    if not isinstance(identity, LogicalSubmissionIdentity):
        raise GateMarketError("logical_submission_identity_required")
    canonical = canonical_submission_bytes(identity.submission)
    expected_hash = f"sha256:{hashlib.sha256(canonical).hexdigest()}"
    if (
        client_text != identity.client_text
        or canonical != identity.canonical_bytes
        or expected_hash != identity.full_hash
        or logical_client_text(identity.submission) != identity.client_text
    ):
        raise GateMarketError("logical_client_text_mapping_mismatch")
    return client_text


def build_futures_close_order(
    *,
    metadata: FuturesContract,
    position: FencedPositionSnapshot,
    expected_fencing_token: int,
    now: datetime,
    requested_quantity: Decimal | None,
    full_close: bool,
    price: Decimal,
    identity: LogicalSubmissionIdentity,
    size_capability: DecimalSizeCapabilityAttestation | None = None,
) -> ReduceOnlyOrder:
    """Build a partial reduce-only or full close from fresh fenced authority."""
    if not isinstance(position, FencedPositionSnapshot):
        raise GateMarketError("authoritative_position_snapshot_required")
    if position.contract != metadata.name:
        raise GateMarketError("position_contract_mismatch")
    if (
        not isinstance(position.size, Decimal)
        or not position.size.is_finite()
        or position.size.is_zero()
    ):
        raise GateMarketError("open_position_required")
    if (
        isinstance(expected_fencing_token, bool)
        or not isinstance(expected_fencing_token, int)
        or isinstance(position.fencing_token, bool)
        or not isinstance(position.fencing_token, int)
        or position.fencing_token != expected_fencing_token
    ):
        raise GateMarketError("stale_fencing_token")
    if (
        not isinstance(now, datetime)
        or not isinstance(position.observed_at, datetime)
        or now.utcoffset() != timedelta(0)
        or position.observed_at.utcoffset() != timedelta(0)
        or now < position.observed_at
        or now - position.observed_at > _MAX_POSITION_AGE
    ):
        raise GateMarketError("stale_position_snapshot")

    close_side = OrderSide.SELL if position.size > 0 else OrderSide.BUY
    rounded_price = quantize_entry(price, metadata, close_side)
    if not isinstance(identity, LogicalSubmissionIdentity):
        raise GateMarketError("logical_submission_identity_required")
    submission = identity.submission
    if full_close:
        if requested_quantity is not None:
            raise GateMarketError("full_close_quantity_must_be_absent")
        economic_quantity = abs(position.size)
        signed_size = Decimal(0)
    else:
        if requested_quantity is None:
            raise GateMarketError("partial_close_quantity_required")
        economic_quantity = abs(
            _quantize_close_contract_size(
                requested_quantity,
                metadata,
                environment=submission.environment,
                hashed_account=submission.hashed_subaccount,
                now=now,
                size_capability=size_capability,
            )
        )
        if economic_quantity > abs(position.size):
            raise GateMarketError("reverse_exposure_prohibited")
        signed_size = -economic_quantity if position.size > 0 else economic_quantity

    if (
        submission.environment is not Environment.TESTNET
        or submission.action is not SubmissionAction.CLOSE
        or submission.side is not close_side
        or submission.quantized_price != rounded_price
        or submission.quantized_quantity != economic_quantity
    ):
        raise GateMarketError("logical_close_identity_mismatch")
    client_text = validate_ordinary_client_text(identity.client_text, identity)
    return ReduceOnlyOrder(
        contract=metadata.name,
        size=signed_size,
        price=rounded_price,
        text=client_text,
        side=close_side,
        economic_quantity=economic_quantity,
        close=full_close,
    )


def _mapping(payload: object) -> Mapping[str, object]:
    if not isinstance(payload, Mapping):
        raise GateMarketError("mapping_payload_required")
    return payload


def _positive_decimal(payload: Mapping[str, object], field: str) -> Decimal:
    value = payload.get(field)
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise GateMarketError("decimal_metadata_required")
    try:
        result = Decimal(value)
    except InvalidOperation, ValueError:
        raise GateMarketError("decimal_metadata_required") from None
    if not result.is_finite() or result <= 0:
        raise GateMarketError("positive_decimal_metadata_required")
    return result


def _nonnegative_integer(payload: Mapping[str, object], field: str) -> int:
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GateMarketError("nonnegative_integer_metadata_required")
    return value


def _quantize_close_contract_size(
    value: Decimal,
    metadata: FuturesContract,
    *,
    environment: Environment,
    hashed_account: str,
    now: datetime,
    size_capability: DecimalSizeCapabilityAttestation | None,
) -> Decimal:
    """Quantize an exposure-reducing close without creating a new exposure budget."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise GateMarketError("quantity_rejected")
    if metadata.enable_decimal:
        if not isinstance(
            size_capability,
            DecimalSizeCapabilityAttestation,
        ) or not _valid_size_capability(
            size_capability,
            metadata=metadata,
            environment=environment,
            hashed_account=hashed_account,
            now=now,
        ):
            raise GateMarketError("UNSUPPORTED_SIZE_QUANTUM_CAPABILITY")
        quantum = size_capability.size_quantum
    else:
        quantum = Decimal(1)
    try:
        quantity = quantize_quantity(value, quantum)
    except ValueError as exc:
        if str(exc) == "dust_quantity":
            raise GateMarketError("dust_quantity") from None
        raise GateMarketError("quantity_rejected") from None
    if abs(quantity) < metadata.size_min:
        raise GateMarketError("dust_quantity")
    if abs(quantity) > metadata.size_max:
        raise GateMarketError("quantity_out_of_bounds")
    return quantity


def _decimal_text(value: Decimal) -> str:
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text
