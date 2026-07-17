"""Testnet-only Gate REST port with authoritative trigger reconciliation."""

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation

from money_pipe.config import TESTNET_GATE_REST_URL, Environment
from money_pipe.domain.enums import OrderSide, SubmissionAction
from money_pipe.exchange.gate.market import (
    GateMarketError,
    parse_perpetual_readback,
    parse_risk_tiers,
    resolve_leverage,
    select_perpetual,
    validate_ordinary_client_text,
)
from money_pipe.exchange.gate.models import (
    FuturesContract,
    FuturesFill,
    FuturesOrder,
    FuturesOrderReconciliationState,
    FuturesOrderSubmission,
    GateContractError,
    GateHttpRequest,
    GateHttpResponse,
    GateTransport,
    PerpetualCapabilityAttestation,
    PerpetualCapabilityEvidence,
    PerpetualCapabilityPort,
    PerpetualReadback,
    ReduceOnlyOrder,
    TriggerReconciliationState,
    TriggerRequest,
    TriggerSubmission,
)
from money_pipe.exchange.gate.signing import GateSigningError, sign_request
from money_pipe.execution.identity import LogicalSubmissionIdentity

_CONTRACT = re.compile(r"[A-Z0-9]{1,32}_USDT\Z")
_VENUE_IDENTIFIER = re.compile(r"[1-9][0-9]{0,63}\Z")
_PAGE_SIZE = 100
_MAX_PAGES = 100


class GateApiError(GateContractError):
    """Safe Gate transport/schema error containing only a stable code."""


class GateUnknownOutcomeError(GateApiError):
    """A write response that cannot establish whether Gate applied the mutation."""


class GateRestClient:
    """REST-only testnet adapter; unknown writes become reconciliation reads."""

    __slots__ = (
        "_api_key",
        "_api_secret",
        "_base_url",
        "_capability_port",
        "_clock",
        "_transport",
    )

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: bytes,
        transport: GateTransport,
        clock: Callable[[], datetime],
        base_url: str = TESTNET_GATE_REST_URL,
        capability_port: PerpetualCapabilityPort | None = None,
    ) -> None:
        if base_url != TESTNET_GATE_REST_URL:
            raise GateSigningError("testnet_host_required")
        self._api_key = api_key
        self._api_secret = api_secret
        self._transport = transport
        self._clock = clock
        self._base_url = base_url
        self._capability_port = capability_port

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        body: bytes = b"",
        request_expiry_ms: int | None = None,
    ) -> GateHttpResponse:
        """Sign and send one exact-byte request through the injected transport."""
        return await self._request_at(
            method,
            path,
            query=query,
            body=body,
            request_expiry_ms=request_expiry_ms,
            now=self._clock(),
        )

    async def _request_at(
        self,
        method: str,
        path: str,
        *,
        query: str,
        body: bytes,
        request_expiry_ms: int | None,
        now: datetime,
    ) -> GateHttpResponse:
        """Send using the same clock observation that defines its recovery window."""
        if not isinstance(path, str) or not path.startswith("/") or "?" in path or "\n" in path:
            raise GateSigningError("relative_gate_path_required")
        timestamp_seconds = int(now.timestamp())
        current_ms = timestamp_seconds * 1_000 + now.microsecond // 1_000
        expiry_ms = current_ms + 30_000 if request_expiry_ms is None else request_expiry_ms
        if isinstance(expiry_ms, bool) or not isinstance(expiry_ms, int) or expiry_ms <= current_ms:
            raise GateSigningError("future_request_expiry_ms_required")
        full_path = f"/api/v4{path}"
        signed = sign_request(
            api_key=self._api_key,
            api_secret=self._api_secret,
            method=method,
            path=full_path,
            query=query,
            body=body,
            timestamp_seconds=timestamp_seconds,
            request_expiry_ms=expiry_ms,
        )
        suffix = f"?{query}" if query else ""
        response = await self._transport.send(
            GateHttpRequest(
                method=method,
                url=f"{self._base_url}{path}{suffix}",
                path=path,
                query=query,
                headers=signed.headers,
                body=signed.body,
            )
        )
        if response.status_code in {408, 429} or response.status_code >= 500:
            raise GateUnknownOutcomeError("gate_request_outcome_unknown")
        if response.status_code < 200 or response.status_code >= 300:
            raise GateApiError("gate_request_rejected")
        return response

    async def configure_perpetual(
        self,
        *,
        contract: str,
        leverage_range: tuple[Decimal, Decimal],
        risk_policy_max: Decimal,
    ) -> PerpetualReadback:
        """Attest safety, set isolated leverage, and verify every write readback."""
        _require_contract(contract)
        metadata = await self._get_contract(contract)
        tiers_response = await self.request(
            "GET",
            "/futures/usdt/risk_limit_tiers",
            query=f"contract={contract}",
        )
        tiers = parse_risk_tiers(_sequence(tiers_response.payload))
        before_response = await self.request("GET", f"/futures/usdt/positions/{contract}")
        before = parse_perpetual_readback(before_response.payload, tiers)
        if before.contract != contract:
            raise GateMarketError("readback_contract_mismatch")
        leverage = resolve_leverage(
            leverage_range,
            metadata=metadata,
            current=before,
            risk_policy_max=risk_policy_max,
        )
        await self._require_perpetual_capability(contract)

        leverage_text = _decimal_text(leverage)
        mutation_response = await self.request(
            "POST",
            f"/futures/usdt/positions/{contract}/leverage",
            query=f"leverage={leverage_text}",
        )
        mutation_readback = parse_perpetual_readback(mutation_response.payload, tiers)
        _validate_leverage_write(
            mutation_readback,
            expected_contract=contract,
            expected_leverage=leverage,
            initial_risk_limit=before.risk_limit,
        )

        after_response = await self.request("GET", f"/futures/usdt/positions/{contract}")
        after = parse_perpetual_readback(after_response.payload, tiers)
        _validate_leverage_write(
            after,
            expected_contract=contract,
            expected_leverage=leverage,
            initial_risk_limit=before.risk_limit,
        )
        return after

    async def create_trigger(
        self,
        request: TriggerRequest,
        *,
        request_expiry_ms: int,
    ) -> TriggerSubmission:
        """Submit once; every ambiguous outcome switches to read-only reconciliation."""
        _validate_trigger_request(request)
        submitted_at = self._clock()
        sent_at_seconds = Decimal(int(submitted_at.timestamp()))
        try:
            response = await self._request_at(
                "POST",
                "/futures/usdt/price_orders",
                query="",
                body=request.body,
                request_expiry_ms=request_expiry_ms,
                now=submitted_at,
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            return await self._reconcile_trigger_unknown(
                request,
                sent_at_seconds=sent_at_seconds,
                request_expiry_ms=request_expiry_ms,
            )
        parent_id = _identifier(_mapping(response.payload), "id_string", "id")
        return TriggerSubmission(
            state=TriggerReconciliationState.SUBMITTED,
            parent_id=parent_id,
            child_trade_id=None,
        )

    async def create_futures_order(
        self,
        order: FuturesOrder,
        *,
        identity: LogicalSubmissionIdentity,
        request_expiry_ms: int,
    ) -> FuturesOrderSubmission:
        """Submit an ordinary futures order once and reconcile every unknown write."""
        _validate_futures_order(order, identity)
        return await self._submit_futures_order(
            order,
            body=order.body,
            request_expiry_ms=request_expiry_ms,
        )

    async def create_reduce_only_order(
        self,
        order: ReduceOnlyOrder,
        *,
        identity: LogicalSubmissionIdentity,
        request_expiry_ms: int,
    ) -> FuturesOrderSubmission:
        """Send the exact bytes owned by a validated reduce-only close DTO."""
        if not isinstance(order, ReduceOnlyOrder):
            raise GateApiError("reduce_only_order_required")
        normalized = FuturesOrder(
            contract=order.contract,
            size=order.size,
            price=order.price,
            text=order.text,
            tif=order.tif,
            reduce_only=order.reduce_only,
            close=order.close,
        )
        _validate_futures_order(
            normalized,
            identity,
            allow_full_close=True,
            semantic_side=order.side,
            economic_quantity=order.economic_quantity,
        )
        if order.reduce_only is not True:
            raise GateApiError("reduce_only_wire_contract_required")
        return await self._submit_futures_order(
            normalized,
            body=order.body,
            request_expiry_ms=request_expiry_ms,
        )

    async def _submit_futures_order(
        self,
        order: FuturesOrder,
        *,
        body: bytes,
        request_expiry_ms: int,
    ) -> FuturesOrderSubmission:
        submitted_at = self._clock()
        sent_at_seconds = Decimal(int(submitted_at.timestamp()))
        try:
            response = await self._request_at(
                "POST",
                "/futures/usdt/orders",
                query="",
                body=body,
                request_expiry_ms=request_expiry_ms,
                now=submitted_at,
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            return await self._reconcile_futures_order_unknown(
                order,
                sent_at_seconds=sent_at_seconds,
                request_expiry_ms=request_expiry_ms,
            )
        order_id = _identifier(_mapping(response.payload), "id_string", "id")
        return FuturesOrderSubmission(
            state=FuturesOrderReconciliationState.SUBMITTED,
            order_id=order_id,
        )

    async def resolve_trigger(self, parent_id: str) -> TriggerSubmission:
        """Resolve parent, returned child, and authoritative fills as separate records."""
        _require_identifier(parent_id)
        response = await self.request("GET", f"/futures/usdt/price_orders/{parent_id}")
        parent = _mapping(response.payload)
        observed_parent = _identifier(parent, "id_string", "id")
        if observed_parent != parent_id:
            raise GateApiError("parent_identifier_mismatch")
        return await self._resolve_parent(parent)

    async def _get_contract(self, contract: str) -> FuturesContract:
        response = await self.request("GET", f"/futures/usdt/contracts/{contract}")
        return select_perpetual([response.payload], contract, settle="USDT")

    async def _require_perpetual_capability(self, contract: str) -> None:
        if self._capability_port is None:
            raise GateMarketError("UNSUPPORTED_AUTO_ADD_MARGIN_CAPABILITY")
        try:
            attestation = await self._capability_port.attest_perpetual_safety(contract)
        except Exception:
            raise GateMarketError("UNSUPPORTED_AUTO_ADD_MARGIN_CAPABILITY") from None
        if (
            not isinstance(attestation, PerpetualCapabilityAttestation)
            or attestation.contract != contract
            or attestation.auto_add_margin_off is not True
            or attestation.evidence is not PerpetualCapabilityEvidence.GATE_TESTNET_VERIFIED
        ):
            raise GateMarketError("UNSUPPORTED_AUTO_ADD_MARGIN_CAPABILITY")

    async def _reconcile_trigger_unknown(
        self,
        request: TriggerRequest,
        *,
        sent_at_seconds: Decimal,
        request_expiry_ms: int,
    ) -> TriggerSubmission:
        candidates: list[Mapping[str, object]] = []
        for status in ("open", "finished"):
            candidates.extend(
                await self._list_price_orders(
                    status=status,
                    contract=request.contract,
                )
            )
        matches = [
            item
            for item in candidates
            if _matches_trigger_request(
                item,
                request,
                sent_at_seconds=sent_at_seconds,
                request_expiry_ms=request_expiry_ms,
            )
        ]
        if len(matches) != 1:
            return TriggerSubmission(
                state=TriggerReconciliationState.AMBIGUOUS,
                parent_id=None,
                child_trade_id=None,
            )
        return await self._resolve_parent(matches[0])

    async def _reconcile_futures_order_unknown(
        self,
        order: FuturesOrder,
        *,
        sent_at_seconds: Decimal,
        request_expiry_ms: int,
    ) -> FuturesOrderSubmission:
        candidates: list[Mapping[str, object]] = []
        for status in ("open", "finished"):
            candidates.extend(
                await self._list_futures_orders(status=status, contract=order.contract)
            )
        matches = [
            candidate
            for candidate in candidates
            if _matches_futures_order(
                candidate,
                order,
                sent_at_seconds=sent_at_seconds,
                request_expiry_ms=request_expiry_ms,
            )
        ]
        if len(matches) != 1:
            return FuturesOrderSubmission(
                state=FuturesOrderReconciliationState.AMBIGUOUS,
                order_id=None,
            )
        return await self._resolve_futures_order(matches[0], order)

    async def _list_futures_orders(
        self,
        *,
        status: str,
        contract: str,
    ) -> list[Mapping[str, object]]:
        records: list[Mapping[str, object]] = []
        offset = 0
        for _ in range(_MAX_PAGES):
            response = await self.request(
                "GET",
                "/futures/usdt/orders",
                query=(f"status={status}&contract={contract}&limit={_PAGE_SIZE}&offset={offset}"),
            )
            page = _sequence(response.payload)
            if len(page) > _PAGE_SIZE:
                raise GateApiError("futures_order_page_size_exceeded")
            records.extend(_mapping(item) for item in page)
            if len(page) < _PAGE_SIZE:
                return records
            offset += _PAGE_SIZE
        raise GateApiError("futures_order_pagination_limit_exceeded")

    async def _resolve_futures_order(
        self,
        observed: Mapping[str, object],
        requested: FuturesOrder,
    ) -> FuturesOrderSubmission:
        order_id = _identifier(observed, "id_string", "id")
        if observed.get("contract") != requested.contract:
            raise GateApiError("order_contract_mismatch")
        if observed.get("text") != requested.text:
            raise GateApiError("order_client_text_mismatch")
        status = observed.get("status")
        if status not in {"open", "finished"}:
            raise GateApiError("order_status_required")
        finish_as: str | None = None
        if status == "finished":
            finish_as = _required_status(observed.get("finish_as"), "order_finish_as_required")
        size = _required_order_decimal(observed.get("size"), "valid_order_size_required")
        left = _required_order_decimal(observed.get("left"), "valid_order_left_required")
        if (
            size != requested.size
            or abs(left) > abs(size)
            or (not left.is_zero() and left.is_signed() != size.is_signed())
        ):
            raise GateApiError("order_size_left_mismatch")
        fills = await self._list_child_fills(contract=requested.contract, child_id=order_id)
        position_size = await self._read_position_size(requested.contract)
        fill_total = sum((fill.size for fill in fills), start=Decimal(0))
        truth = (
            fill_total == size - left
            and position_size == -left
            and all(fill.size.is_signed() == size.is_signed() for fill in fills)
        )
        if status == "open":
            state = (
                FuturesOrderReconciliationState.ORDER_OPEN
                if truth
                else FuturesOrderReconciliationState.AMBIGUOUS
            )
        else:
            state = (
                FuturesOrderReconciliationState.RECONCILED
                if finish_as == "filled" and left.is_zero() and bool(fills) and truth
                else FuturesOrderReconciliationState.FAILED
            )
        return FuturesOrderSubmission(
            state=state,
            order_id=order_id,
            fill_ids=tuple(fill.fill_id for fill in fills),
            finish_as=finish_as,
            fills=fills,
            order_size=size,
            order_left=left,
            position_size=position_size,
        )

    async def _list_price_orders(
        self,
        *,
        status: str,
        contract: str,
    ) -> list[Mapping[str, object]]:
        records: list[Mapping[str, object]] = []
        offset = 0
        for _ in range(_MAX_PAGES):
            response = await self.request(
                "GET",
                "/futures/usdt/price_orders",
                query=(f"status={status}&contract={contract}&limit={_PAGE_SIZE}&offset={offset}"),
            )
            page = _sequence(response.payload)
            if len(page) > _PAGE_SIZE:
                raise GateApiError("price_order_page_size_exceeded")
            records.extend(_mapping(item) for item in page)
            if len(page) < _PAGE_SIZE:
                return records
            offset += _PAGE_SIZE
        raise GateApiError("price_order_pagination_limit_exceeded")

    async def _resolve_parent(
        self,
        parent: Mapping[str, object],
    ) -> TriggerSubmission:
        parent_id = _identifier(parent, "id_string", "id")
        status = parent.get("status")
        if status == "open":
            if _optional_identifier(parent.get("trade_id")) is not None:
                raise GateApiError("open_parent_child_present")
            return TriggerSubmission(
                state=TriggerReconciliationState.PARENT_OPEN,
                parent_id=parent_id,
                child_trade_id=None,
            )
        if status in {"inactive", "invalid"}:
            finish_as = _optional_status(parent.get("finish_as"))
            return TriggerSubmission(
                state=TriggerReconciliationState.FAILED,
                parent_id=parent_id,
                child_trade_id=None,
                parent_finish_as=finish_as,
            )
        if status != "finished":
            raise GateApiError("parent_status_required")

        finish_as = _required_status(parent.get("finish_as"), "parent_finish_as_required")
        if finish_as not in {"cancelled", "succeeded", "failed", "expired"}:
            raise GateApiError("parent_finish_as_rejected")
        child_id = _optional_identifier(parent.get("trade_id"))
        if finish_as != "succeeded" or child_id is None:
            return TriggerSubmission(
                state=TriggerReconciliationState.FAILED,
                parent_id=parent_id,
                child_trade_id=child_id,
                parent_finish_as=finish_as,
            )

        contract = _parent_contract(parent)
        child_response = await self.request("GET", f"/futures/usdt/orders/{child_id}")
        child = _mapping(child_response.payload)
        observed_child = _identifier(child, "id_string", "id")
        if observed_child != child_id:
            raise GateApiError("child_identifier_mismatch")
        if child.get("contract") != contract:
            raise GateApiError("child_contract_mismatch")
        child_status = child.get("status")
        if child_status not in {"open", "finished"}:
            raise GateApiError("child_status_required")
        child_finish_as: str | None = None
        if child_status == "finished":
            child_finish_as = _required_status(
                child.get("finish_as"),
                "child_finish_as_required",
            )
            if child_finish_as not in {
                "filled",
                "cancelled",
                "liquidated",
                "ioc",
                "auto_deleveraged",
                "reduce_only",
                "position_closed",
                "reduce_out",
                "stp",
            }:
                raise GateApiError("child_finish_as_rejected")

        child_size = _required_order_decimal(child.get("size"), "valid_child_size_required")
        child_left = _required_order_decimal(child.get("left"), "valid_child_left_required")
        if (
            child_size.is_zero()
            or abs(child_left) > abs(child_size)
            or (not child_left.is_zero() and child_left.is_signed() != child_size.is_signed())
        ):
            raise GateApiError("valid_child_size_left_required")

        fills = await self._list_child_fills(contract=contract, child_id=child_id)
        position_size = await self._read_position_size(contract)
        fill_total = sum((fill.size for fill in fills), start=Decimal(0))
        executed_size = child_size - child_left
        authoritative_truth = (
            fill_total == executed_size
            and position_size == -child_left
            and all(fill.size.is_signed() == child_size.is_signed() for fill in fills)
        )
        if child_status == "open":
            state = (
                TriggerReconciliationState.CHILD_OPEN
                if authoritative_truth
                else TriggerReconciliationState.AMBIGUOUS
            )
        else:
            state = (
                TriggerReconciliationState.RECONCILED
                if child_finish_as == "filled"
                and child_left.is_zero()
                and bool(fills)
                and authoritative_truth
                else TriggerReconciliationState.FAILED
            )
        return TriggerSubmission(
            state=state,
            parent_id=parent_id,
            child_trade_id=child_id,
            fill_ids=tuple(fill.fill_id for fill in fills),
            parent_finish_as=finish_as,
            child_finish_as=child_finish_as,
            fills=fills,
            order_size=child_size,
            order_left=child_left,
            position_size=position_size,
        )

    async def _list_child_fills(self, *, contract: str, child_id: str) -> tuple[FuturesFill, ...]:
        fills: list[FuturesFill] = []
        fill_ids: set[str] = set()
        offset = 0
        for _ in range(_MAX_PAGES):
            response = await self.request(
                "GET",
                "/futures/usdt/my_trades",
                query=(f"contract={contract}&order={child_id}&limit={_PAGE_SIZE}&offset={offset}"),
            )
            page = _sequence(response.payload)
            if len(page) > _PAGE_SIZE:
                raise GateApiError("fill_page_size_exceeded")
            for payload in page:
                fill = _mapping(payload)
                if fill.get("contract") != contract:
                    raise GateApiError("fill_contract_mismatch")
                if _optional_identifier(fill.get("order_id")) != child_id:
                    raise GateApiError("fill_order_identifier_mismatch")
                fill_id = _identifier(fill, "id", "id")
                if fill_id in fill_ids:
                    raise GateApiError("duplicate_fill_identifier")
                size = _required_order_decimal(fill.get("size"), "valid_fill_size_required")
                if size.is_zero():
                    raise GateApiError("valid_fill_size_required")
                price = _required_order_decimal(fill.get("price"), "valid_fill_price_required")
                if price <= 0:
                    raise GateApiError("valid_fill_price_required")
                create_time = _required_order_decimal(
                    fill.get("create_time"),
                    "valid_fill_time_required",
                )
                if create_time <= 0:
                    raise GateApiError("valid_fill_time_required")
                fill_ids.add(fill_id)
                fills.append(
                    FuturesFill(
                        fill_id=fill_id,
                        order_id=child_id,
                        contract=contract,
                        size=size,
                        price=price,
                        create_time=create_time,
                    )
                )
            if len(page) < _PAGE_SIZE:
                return tuple(fills)
            offset += _PAGE_SIZE
        raise GateApiError("fill_pagination_limit_exceeded")

    async def _read_position_size(self, contract: str) -> Decimal:
        response = await self.request("GET", f"/futures/usdt/positions/{contract}")
        position = _mapping(response.payload)
        if position.get("contract") != contract:
            raise GateApiError("position_contract_mismatch")
        return _required_order_decimal(position.get("size"), "valid_position_size_required")


def _validate_leverage_write(
    readback: PerpetualReadback,
    *,
    expected_contract: str,
    expected_leverage: Decimal,
    initial_risk_limit: Decimal,
) -> None:
    if readback.contract != expected_contract or readback.leverage != expected_leverage:
        raise GateMarketError("leverage_readback_mismatch")
    if readback.risk_limit != initial_risk_limit:
        raise GateMarketError("risk_tier_changed_after_leverage_write")


def _matches_trigger_request(
    parent: Mapping[str, object],
    request: TriggerRequest,
    *,
    sent_at_seconds: Decimal,
    request_expiry_ms: int,
) -> bool:
    created = _normalized_decimal(parent.get("create_time"))
    if created is None:
        return False
    expiry_seconds = Decimal(request_expiry_ms) / Decimal(1_000)
    if created < sent_at_seconds or created > expiry_seconds:
        return False
    expected = request.payload
    return all(_projected_equal(parent.get(key), value) for key, value in expected.items())


def _matches_futures_order(
    observed: Mapping[str, object],
    requested: FuturesOrder,
    *,
    sent_at_seconds: Decimal,
    request_expiry_ms: int,
) -> bool:
    created = _normalized_decimal(observed.get("create_time"))
    if created is None:
        return False
    expiry_seconds = Decimal(request_expiry_ms) / Decimal(1_000)
    if created < sent_at_seconds or created > expiry_seconds:
        return False
    return (
        observed.get("contract") == requested.contract
        and observed.get("text") == requested.text
        and _normalized_decimal(observed.get("size")) == requested.size
        and _normalized_decimal(observed.get("price")) == requested.price
        and observed.get("tif") == requested.tif
        and observed.get("is_reduce_only") is requested.reduce_only
        and observed.get("is_close") is requested.close
    )


def _projected_equal(observed: object, expected: object) -> bool:
    if isinstance(expected, Mapping):
        if not isinstance(observed, Mapping):
            return False
        return all(
            key in observed and _projected_equal(observed[key], value)
            for key, value in expected.items()
        )
    if isinstance(expected, bool):
        return observed is expected
    expected_decimal = _normalized_decimal(expected)
    observed_decimal = _normalized_decimal(observed)
    if expected_decimal is not None and observed_decimal is not None:
        return expected_decimal == observed_decimal
    return observed == expected


def _validate_trigger_request(request: TriggerRequest) -> None:
    if not isinstance(request, TriggerRequest):
        raise GateApiError("trigger_request_required")
    _require_contract(request.contract)
    if not isinstance(request.position, str) or request.position not in {"LONG", "SHORT"}:
        raise GateApiError("closed_position_direction_required")
    try:
        size = Decimal(request.signed_size)
        trigger = Decimal(request.trigger_price)
    except InvalidOperation, TypeError, ValueError:
        raise GateApiError("valid_trigger_decimal_required") from None
    if (
        not size.is_finite()
        or size.is_zero()
        or not trigger.is_finite()
        or trigger <= 0
        or isinstance(request.expiration_seconds, bool)
        or not isinstance(request.expiration_seconds, int)
        or request.expiration_seconds <= 0
    ):
        raise GateApiError("valid_trigger_request_required")
    if (request.position == "LONG" and size >= 0) or (request.position == "SHORT" and size <= 0):
        raise GateApiError("non_reversing_trigger_size_required")


def _validate_futures_order(
    order: FuturesOrder,
    identity: LogicalSubmissionIdentity,
    *,
    allow_full_close: bool = False,
    semantic_side: OrderSide | None = None,
    economic_quantity: Decimal | None = None,
) -> None:
    if not isinstance(order, FuturesOrder):
        raise GateApiError("futures_order_required")
    _require_contract(order.contract)
    validate_ordinary_client_text(order.text, identity)
    if (
        not isinstance(order.size, Decimal)
        or not order.size.is_finite()
        or not isinstance(order.price, Decimal)
        or not order.price.is_finite()
        or order.price < 0
        or not isinstance(order.tif, str)
        or order.tif not in {"gtc", "ioc", "poc"}
        or not isinstance(order.reduce_only, bool)
        or not isinstance(order.close, bool)
    ):
        raise GateApiError("valid_futures_order_required")
    if (
        (order.size.is_zero() and order.size.is_signed())
        or (order.price.is_zero() and order.price.is_signed())
        or (
            isinstance(economic_quantity, Decimal)
            and economic_quantity.is_zero()
            and economic_quantity.is_signed()
        )
    ):
        raise GateApiError("noncanonical_zero")
    if order.close:
        if not order.size.is_zero() or order.reduce_only is not True:
            raise GateApiError("full_close_wire_contract_required")
    elif order.size.is_zero():
        raise GateApiError("nonzero_order_size_required")
    if order.price.is_zero() and order.tif != "ioc":
        raise GateApiError("market_order_ioc_required")

    submission = identity.submission
    expected_price = (
        Decimal(0) if submission.quantized_price is None else submission.quantized_price
    )
    side_matches_wire = (submission.side is OrderSide.BUY and order.size > 0) or (
        submission.side is OrderSide.SELL and order.size < 0
    )
    common_mismatch = (
        submission.environment is not Environment.TESTNET or order.price != expected_price
    )
    if submission.action is SubmissionAction.CREATE:
        mismatch = (
            common_mismatch
            or order.reduce_only
            or order.close
            or not side_matches_wire
            or abs(order.size) != submission.quantized_quantity
        )
    elif submission.action is SubmissionAction.CLOSE:
        mismatch = common_mismatch or not order.reduce_only
        if order.close:
            mismatch = mismatch or (
                not allow_full_close
                or semantic_side is not submission.side
                or not isinstance(economic_quantity, Decimal)
                or not economic_quantity.is_finite()
                or economic_quantity != submission.quantized_quantity
            )
        else:
            mismatch = mismatch or (
                not side_matches_wire
                or abs(order.size) != submission.quantized_quantity
                or (semantic_side is not None and semantic_side is not submission.side)
                or (
                    economic_quantity is not None
                    and economic_quantity != submission.quantized_quantity
                )
            )
    else:
        mismatch = True
    if mismatch:
        raise GateApiError("logical_order_identity_mismatch")


def _parent_contract(parent: Mapping[str, object]) -> str:
    initial = parent.get("initial")
    if not isinstance(initial, Mapping):
        raise GateApiError("parent_initial_required")
    contract = initial.get("contract")
    if not isinstance(contract, str):
        raise GateApiError("parent_contract_required")
    try:
        _require_contract(contract)
    except GateMarketError:
        raise GateApiError("parent_contract_required") from None
    return contract


def _require_contract(contract: str) -> None:
    if not isinstance(contract, str) or _CONTRACT.fullmatch(contract) is None:
        raise GateMarketError("exact_usdt_contract_required")


def _mapping(payload: object) -> Mapping[str, object]:
    if not isinstance(payload, Mapping):
        raise GateApiError("mapping_response_required")
    return payload


def _sequence(payload: object) -> Sequence[object]:
    if not isinstance(payload, Sequence) or isinstance(payload, (str, bytes, bytearray)):
        raise GateApiError("sequence_response_required")
    return payload


def _identifier(payload: Mapping[str, object], preferred: str, fallback: str) -> str:
    value = payload.get(preferred, payload.get(fallback))
    identifier = _optional_identifier(value)
    if identifier is None:
        raise GateApiError("venue_identifier_required")
    return identifier


def _optional_identifier(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return str(value)
    if isinstance(value, str) and _VENUE_IDENTIFIER.fullmatch(value) is not None:
        return value
    return None


def _require_identifier(value: str) -> None:
    if not isinstance(value, str) or _VENUE_IDENTIFIER.fullmatch(value) is None:
        raise GateApiError("safe_venue_identifier_required")


def _required_status(value: object, code: str) -> str:
    status = _optional_status(value)
    if status is None:
        raise GateApiError(code)
    return status


def _optional_status(value: object) -> str | None:
    if (
        isinstance(value, str)
        and value
        and value.isascii()
        and value.islower()
        and value.replace("_", "").isalpha()
    ):
        return value
    return None


def _normalized_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation, ValueError:
        return None
    return result if result.is_finite() else None


def _required_order_decimal(value: object, code: str) -> Decimal:
    result = _normalized_decimal(value)
    if result is None:
        raise GateApiError(code)
    return result


def _decimal_text(value: Decimal) -> str:
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text
