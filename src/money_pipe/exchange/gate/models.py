"""Secret-free DTOs and ports for the Gate REST adapter boundary."""

import json
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Protocol

import httpx

from money_pipe.config import Environment
from money_pipe.domain.enums import OrderSide
from money_pipe.execution.gate_result import GateOrderReadResult


class GateContractError(ValueError):
    """Stable public adapter error that never reflects malformed input."""

    code: str

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class GateHttpRequest:
    """One fully signed request passed to an injected HTTP transport."""

    method: str
    url: str
    path: str
    query: str
    headers: dict[str, str] = field(repr=False)
    body: bytes


@dataclass(frozen=True, slots=True)
class GateHttpResponse:
    """Transport-neutral Gate response used by production and fake ports."""

    status_code: int
    payload: object


class GateTransport(Protocol):
    """Narrow async transport port; contract tests can replace the network."""

    async def send(self, request: GateHttpRequest) -> GateHttpResponse: ...


class HttpxGateTransport:
    """Concrete HTTP transport that sends the already-signed URL and body unchanged."""

    __slots__ = ("_client",)

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        if not isinstance(request, GateHttpRequest):
            raise GateContractError("valid_gate_http_request_required")
        try:
            response = await self._client.request(
                request.method,
                request.url,
                headers=request.headers,
                content=request.body,
            )
        except httpx.TimeoutException as exc:
            raise TimeoutError("gate_transport_timeout") from exc
        except httpx.RequestError as exc:
            raise ConnectionError("gate_transport_connection_error") from exc
        try:
            payload: object = response.json() if response.content else None
        except UnicodeDecodeError:
            raise GateContractError("gate_response_utf8_invalid") from None
        except json.JSONDecodeError:
            payload = None
        return GateHttpResponse(status_code=response.status_code, payload=payload)


@dataclass(frozen=True, slots=True)
class SpotMarket:
    """Exact tradable Gate spot pair metadata used by the selector boundary."""

    symbol: str
    base: str
    quote: str
    min_base_amount: Decimal
    min_quote_amount: Decimal
    max_base_amount: Decimal
    max_quote_amount: Decimal
    amount_precision: int
    price_precision: int


@dataclass(frozen=True, slots=True)
class SpotOrder:
    """Quantized spot order economics including conservative quote fees."""

    symbol: str
    side: str
    amount: Decimal
    price: Decimal
    gross_quote: Decimal
    fee_quote: Decimal
    all_in_quote: Decimal


@dataclass(frozen=True, slots=True)
class SpotTriggerRequest:
    """Canonical Gate spot LONG stop that sells an exact base quantity."""

    market: str
    amount: Decimal
    trigger_price: Decimal
    expiration_seconds: int

    @classmethod
    def long_stop(
        cls,
        *,
        market: str,
        amount: Decimal,
        trigger_price: Decimal,
        expiration_seconds: int,
    ) -> SpotTriggerRequest:
        return cls(
            market=market,
            amount=amount,
            trigger_price=trigger_price,
            expiration_seconds=expiration_seconds,
        )

    @property
    def payload(self) -> dict[str, object]:
        if (
            not isinstance(self.market, str)
            or not isinstance(self.amount, Decimal)
            or not self.amount.is_finite()
            or self.amount <= 0
            or not isinstance(self.trigger_price, Decimal)
            or not self.trigger_price.is_finite()
            or self.trigger_price <= 0
            or isinstance(self.expiration_seconds, bool)
            or not isinstance(self.expiration_seconds, int)
            or self.expiration_seconds <= 0
        ):
            raise GateContractError("valid_spot_trigger_payload_required")
        return {
            "trigger": {
                "price": _decimal_text(self.trigger_price),
                "rule": "<=",
                "expiration": self.expiration_seconds,
            },
            "put": {
                "type": "market",
                "side": "sell",
                # Gate requires `price` in this DTO even for market orders.
                # Testnet behavior for the conventional zero value remains unverified.
                "price": "0",
                "amount": _decimal_text(self.amount),
                "account": "normal",
                "time_in_force": "ioc",
                "text": "api",
                "auto_borrow": False,
                "auto_repay": False,
            },
            "market": self.market,
        }

    @property
    def body(self) -> bytes:
        try:
            return json.dumps(
                self.payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except GateContractError:
            raise
        except TypeError, ValueError, UnicodeError:
            raise GateContractError("valid_spot_trigger_body_required") from None


@dataclass(frozen=True, slots=True)
class SpotFill:
    """Validated authoritative Gate spot trade for one recovered order."""

    fill_id: str
    order_id: str
    symbol: str
    side: OrderSide
    amount: Decimal
    price: Decimal
    fee: Decimal
    fee_currency: str
    create_time: Decimal
    deal: Decimal | None = None
    role: str | None = None
    point_fee: Decimal = Decimal(0)
    gt_fee: Decimal = Decimal(0)


class SpotOrderReconciliationState(StrEnum):
    """Safe spot-order outcome after one write and authoritative reads."""

    SUBMITTED = "SUBMITTED"
    RECONCILED = "RECONCILED"
    ORDER_OPEN = "ORDER_OPEN"
    AMBIGUOUS = "AMBIGUOUS"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class SpotOrderSubmission(GateOrderReadResult):
    """Spot result backed by an exact logical identity, order, and trades."""

    state: SpotOrderReconciliationState
    order_id: str | None
    fill_ids: tuple[str, ...] = ()
    status: str | None = None
    finish_as: str | None = None
    replacement_allowed: bool = False
    fills: tuple[SpotFill, ...] = ()
    order_amount: Decimal | None = None
    order_left: Decimal | None = None
    filled_base: Decimal | None = None
    filled_quote: Decimal | None = None
    rebated_fee: Decimal = Decimal(0)
    rebated_fee_currency: str | None = None


class SpotTriggerReconciliationState(StrEnum):
    """Safe spot price-order outcome across trigger parent and fired child."""

    SUBMITTED = "SUBMITTED"
    PARENT_OPEN = "PARENT_OPEN"
    CHILD_OPEN = "CHILD_OPEN"
    RECONCILED = "RECONCILED"
    FAILED = "FAILED"
    AMBIGUOUS = "AMBIGUOUS"


@dataclass(frozen=True, slots=True)
class SpotTriggerSubmission:
    """Separately verified spot trigger parent and fired ordinary order."""

    state: SpotTriggerReconciliationState
    parent_id: str | None
    child_order_id: str | None
    parent_status: str | None = None
    child: SpotOrderSubmission | None = None
    replacement_allowed: bool = False


@dataclass(frozen=True, slots=True)
class FuturesContract:
    """Fresh Gate USDT perpetual metadata needed before order construction."""

    name: str
    contract_type: str
    status: str
    in_delisting: bool
    quanto_multiplier: Decimal
    price_tick: Decimal
    size_min: Decimal
    size_max: Decimal
    enable_decimal: bool
    leverage_min: Decimal
    leverage_max: Decimal


@dataclass(frozen=True, slots=True)
class FuturesRiskTier:
    """One Gate risk limit tier."""

    tier: int
    risk_limit: Decimal
    leverage_max: Decimal
    maintenance_rate: Decimal


@dataclass(frozen=True, slots=True)
class PerpetualReadback:
    """Authoritative Gate fields observed after a leverage mutation."""

    contract: str
    leverage: Decimal
    risk_limit: Decimal
    risk_tier_max_leverage: Decimal
    margin_mode: str


class PerpetualCapabilityEvidence(StrEnum):
    """Accepted provenance for capabilities absent from Gate's Position schema."""

    GATE_TESTNET_VERIFIED = "GATE_TESTNET_VERIFIED"


@dataclass(frozen=True, slots=True)
class PerpetualCapabilityAttestation:
    """Independent evidence for a safety property Gate cannot read back directly."""

    contract: str
    auto_add_margin_off: bool
    evidence: PerpetualCapabilityEvidence


class PerpetualCapabilityPort(Protocol):
    """Port supplying independently verified Gate testnet capability evidence."""

    async def attest_perpetual_safety(
        self,
        contract: str,
    ) -> PerpetualCapabilityAttestation: ...


class DecimalSizeCapabilityProvenance(StrEnum):
    """Allowed provenance for a decimal futures-size quantum."""

    GATE_TESTNET_VERIFIED = "GATE_TESTNET_VERIFIED"


@dataclass(frozen=True, slots=True)
class DecimalSizeCapabilityAttestation:
    """Account- and environment-bound evidence for a Gate decimal size quantum."""

    contract: str
    environment: Environment
    hashed_account: str
    observed_at: datetime
    expires_at: datetime
    size_quantum: Decimal
    provenance: DecimalSizeCapabilityProvenance
    evidence_hash: str


@dataclass(frozen=True, slots=True)
class FencedPositionSnapshot:
    """Fresh authoritative exposure protected by an ownership fencing token."""

    contract: str
    size: Decimal
    observed_at: datetime
    fencing_token: int


@dataclass(frozen=True, slots=True)
class ReduceOnlyOrder:
    """Non-reversing futures close payload."""

    contract: str
    size: Decimal
    price: Decimal
    text: str
    side: OrderSide
    economic_quantity: Decimal
    reduce_only: bool = True
    close: bool = False
    tif: str = "gtc"
    _body: bytes = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        try:
            body = json.dumps(
                self.payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except AttributeError, TypeError, ValueError, UnicodeError:
            raise GateContractError("valid_reduce_only_order_body_required") from None
        object.__setattr__(self, "_body", body)

    @property
    def payload(self) -> dict[str, object]:
        return {
            "contract": self.contract,
            "size": _decimal_text(self.size),
            "price": _decimal_text(self.price),
            "text": self.text,
            "tif": self.tif,
            "reduce_only": self.reduce_only,
            "close": self.close,
        }

    @property
    def body(self) -> bytes:
        return self._body


@dataclass(frozen=True, slots=True)
class FuturesOrder:
    """Canonical ordinary Gate futures order with exact wire serialization."""

    contract: str
    size: Decimal
    price: Decimal
    text: str
    tif: str = "gtc"
    reduce_only: bool = False
    close: bool = False

    @property
    def payload(self) -> dict[str, object]:
        if (
            not isinstance(self.contract, str)
            or not isinstance(self.size, Decimal)
            or not self.size.is_finite()
            or not isinstance(self.price, Decimal)
            or not self.price.is_finite()
            or not isinstance(self.text, str)
            or not isinstance(self.tif, str)
            or not isinstance(self.reduce_only, bool)
            or not isinstance(self.close, bool)
        ):
            raise GateContractError("valid_futures_order_payload_required")
        return {
            "contract": self.contract,
            "size": _decimal_text(self.size),
            "price": _decimal_text(self.price),
            "text": self.text,
            "tif": self.tif,
            "reduce_only": self.reduce_only,
            "close": self.close,
        }

    @property
    def body(self) -> bytes:
        try:
            return json.dumps(
                self.payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except TypeError, ValueError, UnicodeError:
            raise GateContractError("valid_futures_order_body_required") from None


@dataclass(frozen=True, slots=True)
class FuturesFill:
    """Validated authoritative Gate futures fill."""

    fill_id: str
    order_id: str
    contract: str
    size: Decimal
    price: Decimal
    fee: Decimal
    create_time: Decimal
    close_size: Decimal = Decimal(0)
    role: str | None = None
    point_fee: Decimal = Decimal(0)
    settle_currency: str = "USDT"


class TriggerReconciliationState(StrEnum):
    """Safe outcome after a trigger submission attempt."""

    SUBMITTED = "SUBMITTED"
    RECONCILED = "RECONCILED"
    AMBIGUOUS = "AMBIGUOUS"
    FAILED = "FAILED"
    PARENT_OPEN = "PARENT_OPEN"
    CHILD_OPEN = "CHILD_OPEN"


class FuturesOrderReconciliationState(StrEnum):
    """Safe ordinary-order outcome after write and authoritative reads."""

    SUBMITTED = "SUBMITTED"
    RECONCILED = "RECONCILED"
    ORDER_OPEN = "ORDER_OPEN"
    AMBIGUOUS = "AMBIGUOUS"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class FuturesOrderSubmission(GateOrderReadResult):
    """Ordinary order result backed by validated order, fills, and position."""

    state: FuturesOrderReconciliationState
    order_id: str | None
    fill_ids: tuple[str, ...] = ()
    finish_as: str | None = None
    replacement_allowed: bool = False
    fills: tuple[FuturesFill, ...] = ()
    order_size: Decimal | None = None
    order_left: Decimal | None = None
    position_size: Decimal | None = None


@dataclass(frozen=True, slots=True)
class TriggerSubmission:
    """Separately verified trigger parent, child order, and fills."""

    state: TriggerReconciliationState
    parent_id: str | None
    child_trade_id: str | None
    fill_ids: tuple[str, ...] = ()
    parent_finish_as: str | None = None
    child_finish_as: str | None = None
    replacement_allowed: bool = False
    fills: tuple[FuturesFill, ...] = ()
    order_size: Decimal | None = None
    order_left: Decimal | None = None
    position_size: Decimal | None = None


@dataclass(frozen=True, slots=True)
class TriggerRequest:
    """Canonical Gate futures price-trigger request."""

    contract: str
    signed_size: str
    trigger_price: str
    position: str
    expiration_seconds: int

    @classmethod
    def stop(
        cls,
        *,
        contract: str,
        signed_size: str,
        trigger_price: str,
        position: str,
        expiration_seconds: int,
    ) -> TriggerRequest:
        """Build a mark-price, isolated, reduce-only protective stop."""
        return cls(
            contract=contract,
            signed_size=signed_size,
            trigger_price=trigger_price,
            position=position,
            expiration_seconds=expiration_seconds,
        )

    @property
    def payload(self) -> dict[str, object]:
        try:
            size = Decimal(self.signed_size)
            trigger = Decimal(self.trigger_price)
        except InvalidOperation, TypeError, ValueError:
            raise GateContractError("valid_trigger_payload_required") from None
        if (
            not isinstance(self.contract, str)
            or not isinstance(self.signed_size, str)
            or not size.is_finite()
            or size.is_zero()
            or not isinstance(self.trigger_price, str)
            or not trigger.is_finite()
            or trigger <= 0
            or not isinstance(self.position, str)
            or self.position not in {"LONG", "SHORT"}
            or isinstance(self.expiration_seconds, bool)
            or not isinstance(self.expiration_seconds, int)
            or self.expiration_seconds <= 0
            or (self.position == "LONG" and size >= 0)
            or (self.position == "SHORT" and size <= 0)
        ):
            raise GateContractError("valid_trigger_payload_required")
        initial: dict[str, object] = {
            "contract": self.contract,
            "price": "0",
            "reduce_only": True,
        }
        if size == size.to_integral_value():
            initial["size"] = int(size)
        else:
            initial["amount"] = _decimal_text(size)
        is_long = self.position == "LONG"
        return {
            "initial": initial,
            "trigger": {
                "strategy_type": 0,
                "price_type": 1,
                "price": self.trigger_price,
                "rule": 2 if is_long else 1,
                "expiration": self.expiration_seconds,
            },
            "order_type": ("plan-close-long-position" if is_long else "plan-close-short-position"),
            "pos_margin_mode": "isolated",
        }

    @property
    def body(self) -> bytes:
        try:
            return json.dumps(
                self.payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except GateContractError:
            raise
        except TypeError, ValueError, UnicodeError:
            raise GateContractError("valid_trigger_body_required") from None


def _decimal_text(value: Decimal) -> str:
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text
