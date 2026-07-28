"""Testnet-only Gate REST port with authoritative order reconciliation."""

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation

from money_pipe.config import TESTNET_GATE_REST_URL, Environment
from money_pipe.domain.enums import OrderLegType, OrderSide, SubmissionAction
from money_pipe.domain.values import ensure_utc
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
    SpotFill,
    SpotOrder,
    SpotOrderReconciliationState,
    SpotOrderSubmission,
    SpotTriggerReconciliationState,
    SpotTriggerRequest,
    SpotTriggerSubmission,
    TriggerReconciliationState,
    TriggerRequest,
    TriggerSubmission,
)
from money_pipe.exchange.gate.signing import GateSigningError, sign_request
from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    require_order_authority,
)
from money_pipe.execution.identity import LogicalSubmissionIdentity
from money_pipe.execution.gate_result import (
    GateAuthoritativeOrderSnapshot,
    GateSubmissionOutcome,
    NormalizedGateFill,
    VenueOrderState,
)

_CONTRACT = re.compile(r"[A-Z0-9]{1,32}_USDT\Z")
_SPOT_PAIR = re.compile(r"[A-Z0-9]{1,32}_USDT\Z")
_CURRENCY = re.compile(r"[A-Z0-9]{1,32}\Z")
_VENUE_IDENTIFIER = re.compile(r"[1-9][0-9]{0,63}\Z")
_PAGE_SIZE = 100
_MAX_PAGES = 100
_ERROR_LABEL = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_RECONCILE_EXISTING_LABELS = frozenset(
    {"DUPLICATE_REQUEST", "ORDER_EXISTS", "REPEATED_CREATION"}
)


class GateApiError(GateContractError):
    """Safe Gate transport/schema error containing only a stable code."""


class GateUnknownOutcomeError(GateApiError):
    """A write response that cannot establish whether Gate applied the mutation."""


class GateDefinitiveRejectionError(GateApiError):
    """A non-ambiguous Gate 4xx response proving the mutation was rejected."""

    error_label: str | None

    def __init__(
        self,
        code: str = "gate_request_rejected",
        *,
        error_label: str | None = None,
    ) -> None:
        self.error_label = error_label
        super().__init__(code)


class GateReadUnavailableError(GateApiError):
    """A read failed without changing the disposition of an earlier POST."""

    error_label: str

    def __init__(self, error_label: str) -> None:
        self.error_label = error_label
        super().__init__("gate_read_unavailable")


class GateReconcileExistingError(GateUnknownOutcomeError):
    """A duplicate-family POST response that requires read-only reconciliation."""

    error_label: str

    def __init__(self, error_label: str) -> None:
        self.error_label = error_label
        super().__init__("gate_reconcile_existing")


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
        path: str,
        *,
        query: str = "",
        request_expiry_ms: int | None = None,
    ) -> GateHttpResponse:
        """Sign and send one read-only GET through the injected transport."""
        return await self._send_at(
            "GET",
            path,
            query=query,
            body=b"",
            request_expiry_ms=request_expiry_ms,
            now=self._clock(),
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        capability: OrderAuthorityCapability,
        query: str = "",
        body: bytes = b"",
        request_expiry_ms: int | None = None,
        now: datetime | None = None,
    ) -> GateHttpResponse:
        """Sign and send one capability-authorized non-GET request."""
        require_order_authority(capability)
        if method == "GET":
            raise GateSigningError("non_get_gate_method_required")
        return await self._send_at(
            method,
            path,
            query=query,
            body=body,
            request_expiry_ms=request_expiry_ms,
            now=self._clock() if now is None else now,
            capability=capability,
        )

    async def _send_at(
        self,
        method: str,
        path: str,
        *,
        query: str,
        body: bytes,
        request_expiry_ms: int | None,
        now: datetime,
        capability: OrderAuthorityCapability | None = None,
    ) -> GateHttpResponse:
        """Send using the same clock observation that defines its recovery window."""
        if method != "GET":
            require_order_authority(capability)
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
        try:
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
        except ConnectionError, OSError, TimeoutError:
            if method == "GET":
                raise GateReadUnavailableError("TRANSPORT_UNAVAILABLE") from None
            raise GateUnknownOutcomeError("gate_request_outcome_unknown")
        if method == "GET" and not 200 <= response.status_code < 300:
            raise GateReadUnavailableError(
                _response_error_label(response) or f"HTTP_{response.status_code}"
            )
        if response.status_code in {408, 429} or response.status_code >= 500:
            raise GateUnknownOutcomeError("gate_request_outcome_unknown")
        if 400 <= response.status_code < 500:
            error_label = _response_error_label(response)
            if error_label in _RECONCILE_EXISTING_LABELS:
                raise GateReconcileExistingError(error_label)
            if error_label is None:
                raise GateUnknownOutcomeError("gate_request_outcome_unknown")
            raise GateDefinitiveRejectionError(error_label=error_label)
        if response.status_code < 200 or response.status_code >= 300:
            raise GateUnknownOutcomeError("gate_request_outcome_unknown")
        return response

    async def configure_perpetual(
        self,
        *,
        capability: OrderAuthorityCapability,
        contract: str,
        leverage_range: tuple[Decimal, Decimal],
        risk_policy_max: Decimal,
    ) -> PerpetualReadback:
        """Attest safety, set isolated leverage, and verify every write readback."""
        require_order_authority(capability)
        _require_contract(contract)
        metadata = await self._get_contract(contract)
        tiers_response = await self.request(
            "/futures/usdt/risk_limit_tiers",
            query=f"contract={contract}",
        )
        tiers = parse_risk_tiers(_sequence(tiers_response.payload))
        before_response = await self.request(f"/futures/usdt/positions/{contract}")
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
        mutation_response = await self._request(
            "POST",
            f"/futures/usdt/positions/{contract}/leverage",
            capability=capability,
            query=f"leverage={leverage_text}",
        )
        mutation_readback = parse_perpetual_readback(mutation_response.payload, tiers)
        _validate_leverage_write(
            mutation_readback,
            expected_contract=contract,
            expected_leverage=leverage,
            initial_risk_limit=before.risk_limit,
        )

        after_response = await self.request(f"/futures/usdt/positions/{contract}")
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
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> TriggerSubmission:
        """Submit once; every ambiguous outcome switches to read-only reconciliation."""
        require_order_authority(capability)
        _validate_trigger_request(request)
        submitted_at = self._clock()
        sent_at_seconds = Decimal(int(submitted_at.timestamp()))
        try:
            response = await self._request(
                "POST",
                "/futures/usdt/price_orders",
                capability=capability,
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

    async def cancel_futures_trigger(
        self,
        parent_id: str,
        *,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> TriggerSubmission:
        """Cancel one exact trigger parent and prove the terminal parent state."""
        require_order_authority(capability)
        _require_identifier(parent_id)
        try:
            response = await self._request(
                "DELETE",
                f"/futures/usdt/price_orders/{parent_id}",
                capability=capability,
                query="",
                request_expiry_ms=request_expiry_ms,
                now=self._clock(),
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            return await self.resolve_trigger(parent_id)
        parent = _mapping(response.payload)
        observed = _identifier(parent, "id_string", "id")
        if observed != parent_id:
            raise GateApiError("parent_identifier_mismatch")
        result = await self._resolve_parent(parent)
        if (
            result.state is not TriggerReconciliationState.FAILED
            or result.parent_finish_as != "cancelled"
        ):
            raise GateApiError("trigger_cancel_not_confirmed")
        return result

    async def reconcile_trigger(
        self,
        request: TriggerRequest,
        *,
        sent_at: datetime,
        request_expiry_ms: int,
        parent_id: str | None = None,
    ) -> TriggerSubmission:
        """Reconcile a trigger by parent ID or its exact request/time window."""
        _validate_trigger_request(request)
        if parent_id is not None:
            _require_identifier(parent_id)
            return await self.resolve_trigger(parent_id)
        return await self._reconcile_trigger_unknown(
            request,
            sent_at_seconds=_reconciliation_sent_at(
                sent_at,
                request_expiry_ms,
            ),
            request_expiry_ms=request_expiry_ms,
        )

    async def create_futures_order(
        self,
        order: FuturesOrder,
        *,
        identity: LogicalSubmissionIdentity,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> FuturesOrderSubmission:
        """Submit an ordinary futures order once and reconcile every unknown write."""
        require_order_authority(capability)
        _validate_futures_order(order, identity)
        return await self._submit_futures_order(
            order,
            body=order.body,
            identity=identity,
            economic_quantity=identity.submission.quantized_quantity,
            capability=capability,
            request_expiry_ms=request_expiry_ms,
        )

    async def reconcile_futures_order(
        self,
        order: FuturesOrder,
        *,
        identity: LogicalSubmissionIdentity,
        sent_at: datetime,
        request_expiry_ms: int,
        gate_order_id: str | None = None,
    ) -> FuturesOrderSubmission:
        """Reconcile a persisted futures submission using read-only Gate calls."""
        if gate_order_id is not None:
            _require_identifier(gate_order_id)
        economic_quantity = identity.submission.quantized_quantity
        _validate_futures_order(
            order,
            identity,
            allow_full_close=True,
            semantic_side=identity.submission.side,
            economic_quantity=economic_quantity,
        )
        if gate_order_id is not None:
            return await self._read_exact_futures_order(
                order,
                identity=identity,
                economic_quantity=economic_quantity,
                gate_order_id=gate_order_id,
            )
        return await self._reconcile_futures_order_unknown(
            order,
            identity=identity,
            economic_quantity=economic_quantity,
            sent_at_seconds=_reconciliation_sent_at(sent_at, request_expiry_ms),
            request_expiry_ms=request_expiry_ms,
            gate_order_id=gate_order_id,
        )

    async def cancel_futures_order(
        self,
        order: FuturesOrder,
        *,
        identity: LogicalSubmissionIdentity,
        gate_order_id: str,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> FuturesOrderSubmission:
        """Cancel one exact ordinary futures order and resolve terminal truth."""
        require_order_authority(capability)
        _require_identifier(gate_order_id)
        economic_quantity = identity.submission.quantized_quantity
        _validate_futures_order(
            order,
            identity,
            allow_full_close=True,
            semantic_side=identity.submission.side,
            economic_quantity=economic_quantity,
        )
        try:
            response = await self._request(
                "DELETE",
                f"/futures/usdt/orders/{gate_order_id}",
                capability=capability,
                query="",
                request_expiry_ms=request_expiry_ms,
                now=self._clock(),
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            return await self._read_exact_futures_order(
                order,
                identity=identity,
                economic_quantity=economic_quantity,
                gate_order_id=gate_order_id,
            )
        return await self._resolve_exact_futures_order_payload(
            _mapping(response.payload),
            order,
            identity=identity,
            economic_quantity=economic_quantity,
            gate_order_id=gate_order_id,
        )

    async def create_spot_order(
        self,
        order: SpotOrder,
        *,
        identity: LogicalSubmissionIdentity,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> SpotOrderSubmission:
        """Submit one identity-bound spot order and recover unknown outcomes by reads."""
        require_order_authority(capability)
        body = _validate_spot_order(order, identity)
        submitted_at = self._clock()
        sent_at_seconds = Decimal(int(submitted_at.timestamp()))
        try:
            response = await self._request(
                "POST",
                "/spot/orders",
                capability=capability,
                query="",
                body=body,
                request_expiry_ms=request_expiry_ms,
                now=submitted_at,
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            pass
        else:
            order_id = _identifier(_mapping(response.payload), "id", "id")
            return SpotOrderSubmission(
                state=SpotOrderReconciliationState.SUBMITTED,
                order_id=order_id,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        return await self._reconcile_spot_order_unknown(
            order,
            identity=identity,
            sent_at_seconds=sent_at_seconds,
            request_expiry_ms=request_expiry_ms,
        )

    async def create_spot_trigger(
        self,
        request: SpotTriggerRequest,
        *,
        identity: LogicalSubmissionIdentity,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> SpotTriggerSubmission:
        """Submit one exact spot price order; ambiguous writes switch to reads."""
        require_order_authority(capability)
        body = _validate_spot_trigger_request(request, identity)
        submitted_at = self._clock()
        sent_at_seconds = Decimal(int(submitted_at.timestamp()))
        try:
            response = await self._request(
                "POST",
                "/spot/price_orders",
                capability=capability,
                query="",
                body=body,
                request_expiry_ms=request_expiry_ms,
                now=submitted_at,
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            return await self._reconcile_spot_trigger_unknown(
                request,
                identity=identity,
                sent_at_seconds=sent_at_seconds,
                request_expiry_ms=request_expiry_ms,
            )
        parent_id = _identifier(_mapping(response.payload), "id_string", "id")
        return SpotTriggerSubmission(
            state=SpotTriggerReconciliationState.SUBMITTED,
            parent_id=parent_id,
            child_order_id=None,
        )

    async def resolve_spot_trigger(
        self,
        parent_id: str,
        request: SpotTriggerRequest,
        *,
        identity: LogicalSubmissionIdentity,
    ) -> SpotTriggerSubmission:
        """Resolve one exact spot trigger parent and its fired ordinary order."""
        _require_identifier(parent_id)
        _validate_spot_trigger_request(request, identity)
        response = await self.request(f"/spot/price_orders/{parent_id}")
        parent = _mapping(response.payload)
        observed_parent = _identifier(parent, "id_string", "id")
        if observed_parent != parent_id:
            raise GateApiError("parent_identifier_mismatch")
        return await self._resolve_spot_trigger_parent(
            parent,
            request,
            identity=identity,
        )

    async def reconcile_spot_trigger(
        self,
        request: SpotTriggerRequest,
        *,
        identity: LogicalSubmissionIdentity,
        sent_at: datetime,
        request_expiry_ms: int,
        parent_id: str | None = None,
    ) -> SpotTriggerSubmission:
        """Reconcile a persisted spot trigger by parent ID or exact time window."""
        _validate_spot_trigger_request(request, identity)
        if parent_id is not None:
            _require_identifier(parent_id)
            return await self.resolve_spot_trigger(
                parent_id,
                request,
                identity=identity,
            )
        return await self._reconcile_spot_trigger_unknown(
            request,
            identity=identity,
            sent_at_seconds=_reconciliation_sent_at(
                sent_at,
                request_expiry_ms,
            ),
            request_expiry_ms=request_expiry_ms,
        )

    async def cancel_spot_trigger(
        self,
        parent_id: str,
        request: SpotTriggerRequest,
        *,
        identity: LogicalSubmissionIdentity,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> SpotTriggerSubmission:
        """Cancel one exact spot trigger and confirm its terminal parent state."""
        require_order_authority(capability)
        _require_identifier(parent_id)
        _validate_spot_trigger_request(request, identity)
        try:
            response = await self._request(
                "DELETE",
                f"/spot/price_orders/{parent_id}",
                capability=capability,
                query="",
                request_expiry_ms=request_expiry_ms,
                now=self._clock(),
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            return await self.resolve_spot_trigger(
                parent_id,
                request,
                identity=identity,
            )
        parent = _mapping(response.payload)
        observed_parent = _identifier(parent, "id_string", "id")
        if observed_parent != parent_id:
            raise GateApiError("parent_identifier_mismatch")
        result = await self._resolve_spot_trigger_parent(
            parent,
            request,
            identity=identity,
        )
        if (
            result.state is not SpotTriggerReconciliationState.FAILED
            or result.parent_status != "cancelled"
            or result.child_order_id is not None
        ):
            raise GateApiError("spot_trigger_cancel_not_confirmed")
        return result

    async def reconcile_spot_order(
        self,
        order: SpotOrder,
        *,
        identity: LogicalSubmissionIdentity,
        sent_at: datetime,
        request_expiry_ms: int,
        gate_order_id: str | None = None,
    ) -> SpotOrderSubmission:
        """Reconcile a persisted spot submission using read-only Gate calls."""
        if gate_order_id is not None:
            _require_identifier(gate_order_id)
        _validate_spot_order(order, identity)
        if gate_order_id is not None:
            return await self._read_exact_spot_order(
                order,
                identity=identity,
                gate_order_id=gate_order_id,
            )
        return await self._reconcile_spot_order_unknown(
            order,
            identity=identity,
            sent_at_seconds=_reconciliation_sent_at(sent_at, request_expiry_ms),
            request_expiry_ms=request_expiry_ms,
            gate_order_id=gate_order_id,
        )

    async def cancel_spot_order(
        self,
        order: SpotOrder,
        *,
        identity: LogicalSubmissionIdentity,
        gate_order_id: str,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> SpotOrderSubmission:
        """Cancel one exact ordinary spot order and resolve its terminal truth."""
        require_order_authority(capability)
        _require_identifier(gate_order_id)
        _validate_spot_order(order, identity)
        try:
            response = await self._request(
                "DELETE",
                f"/spot/orders/{gate_order_id}",
                capability=capability,
                query=f"currency_pair={order.symbol}&account=spot",
                request_expiry_ms=request_expiry_ms,
                now=self._clock(),
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            return await self._read_exact_spot_order(
                order,
                identity=identity,
                gate_order_id=gate_order_id,
            )
        return await self._resolve_exact_spot_order_payload(
            _mapping(response.payload),
            order,
            identity=identity,
            gate_order_id=gate_order_id,
        )

    async def create_reduce_only_order(
        self,
        order: ReduceOnlyOrder,
        *,
        identity: LogicalSubmissionIdentity,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> FuturesOrderSubmission:
        """Send the exact bytes owned by a validated reduce-only close DTO."""
        require_order_authority(capability)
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
            identity=identity,
            economic_quantity=order.economic_quantity,
            capability=capability,
            request_expiry_ms=request_expiry_ms,
        )

    async def _submit_futures_order(
        self,
        order: FuturesOrder,
        *,
        body: bytes,
        identity: LogicalSubmissionIdentity,
        economic_quantity: Decimal,
        capability: OrderAuthorityCapability,
        request_expiry_ms: int,
    ) -> FuturesOrderSubmission:
        submitted_at = self._clock()
        sent_at_seconds = Decimal(int(submitted_at.timestamp()))
        try:
            response = await self._request(
                "POST",
                "/futures/usdt/orders",
                capability=capability,
                query="",
                body=body,
                request_expiry_ms=request_expiry_ms,
                now=submitted_at,
            )
        except GateUnknownOutcomeError, ConnectionError, OSError, TimeoutError:
            return await self._reconcile_futures_order_unknown(
                order,
                identity=identity,
                economic_quantity=economic_quantity,
                sent_at_seconds=sent_at_seconds,
                request_expiry_ms=request_expiry_ms,
            )
        order_id = _identifier(_mapping(response.payload), "id_string", "id")
        return FuturesOrderSubmission(
            state=FuturesOrderReconciliationState.SUBMITTED,
            order_id=order_id,
            outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
        )

    async def resolve_trigger(self, parent_id: str) -> TriggerSubmission:
        """Resolve parent, returned child, and authoritative fills as separate records."""
        _require_identifier(parent_id)
        response = await self.request(f"/futures/usdt/price_orders/{parent_id}")
        parent = _mapping(response.payload)
        observed_parent = _identifier(parent, "id_string", "id")
        if observed_parent != parent_id:
            raise GateApiError("parent_identifier_mismatch")
        return await self._resolve_parent(parent)

    async def _get_contract(self, contract: str) -> FuturesContract:
        response = await self.request(f"/futures/usdt/contracts/{contract}")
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
        identity: LogicalSubmissionIdentity,
        economic_quantity: Decimal,
        sent_at_seconds: Decimal,
        request_expiry_ms: int,
        gate_order_id: str | None = None,
    ) -> FuturesOrderSubmission:
        direct_identifier = gate_order_id or identity.client_text
        try:
            direct = await self.request(
                f"/futures/usdt/orders/{direct_identifier}"
            )
        except (GateReadUnavailableError, GateSigningError) as error:
            return _futures_read_unavailable(_read_error_label(error))
        candidates: list[Mapping[str, object]]
        if isinstance(direct.payload, Mapping):
            candidates = [_mapping(direct.payload)]
        elif isinstance(direct.payload, Sequence) and not isinstance(
            direct.payload,
            (str, bytes, bytearray),
        ):
            if gate_order_id is not None:
                return _futures_read_unavailable("READ_SCHEMA_UNAVAILABLE")
            candidates = [_mapping(item) for item in direct.payload]
            try:
                candidates.extend(
                    await self._list_futures_orders(
                        status="finished",
                        contract=order.contract,
                    )
                )
            except (GateReadUnavailableError, GateSigningError) as error:
                return _futures_read_unavailable(_read_error_label(error))
        else:
            return _futures_read_unavailable("READ_SCHEMA_UNAVAILABLE")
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
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        try:
            return await self._resolve_futures_order(
                matches[0],
                order,
                identity=identity,
                economic_quantity=economic_quantity,
            )
        except (GateReadUnavailableError, GateSigningError) as error:
            return _futures_read_unavailable(_read_error_label(error))

    async def _reconcile_spot_order_unknown(
        self,
        order: SpotOrder,
        *,
        identity: LogicalSubmissionIdentity,
        sent_at_seconds: Decimal,
        request_expiry_ms: int,
        gate_order_id: str | None = None,
    ) -> SpotOrderSubmission:
        direct_identifier = gate_order_id or identity.client_text
        try:
            direct = await self.request(
                f"/spot/orders/{direct_identifier}",
                query=f"currency_pair={order.symbol}&account=spot",
            )
        except (GateReadUnavailableError, GateSigningError) as error:
            return _spot_read_unavailable(_read_error_label(error))
        candidates: list[Mapping[str, object]]
        if isinstance(direct.payload, Mapping):
            candidates = [_mapping(direct.payload)]
        elif isinstance(direct.payload, Sequence) and not isinstance(
            direct.payload,
            (str, bytes, bytearray),
        ):
            if gate_order_id is not None:
                return _spot_read_unavailable("READ_SCHEMA_UNAVAILABLE")
            candidates = [_mapping(item) for item in direct.payload]
            try:
                candidates.extend(
                    await self._list_spot_orders(
                        status="finished",
                        currency_pair=order.symbol,
                    )
                )
            except (GateReadUnavailableError, GateSigningError) as error:
                return _spot_read_unavailable(_read_error_label(error))
        else:
            return _spot_read_unavailable("READ_SCHEMA_UNAVAILABLE")
        identity_candidates = [
            candidate
            for candidate in candidates
            if _matches_spot_identity_window(
                candidate,
                client_text=identity.client_text,
                sent_at_seconds=sent_at_seconds,
                request_expiry_ms=request_expiry_ms,
            )
        ]
        if not identity_candidates:
            return SpotOrderSubmission(
                state=SpotOrderReconciliationState.AMBIGUOUS,
                order_id=None,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        if len(identity_candidates) > 1:
            return SpotOrderSubmission(
                state=SpotOrderReconciliationState.AMBIGUOUS,
                order_id=None,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        candidate = identity_candidates[0]
        if not _matches_spot_order(
            candidate,
            order,
            client_text=identity.client_text,
            sent_at_seconds=sent_at_seconds,
            request_expiry_ms=request_expiry_ms,
        ):
            return SpotOrderSubmission(
                state=SpotOrderReconciliationState.AMBIGUOUS,
                order_id=None,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        try:
            return await self._resolve_spot_order(candidate, order, identity=identity)
        except (GateReadUnavailableError, GateSigningError) as error:
            return _spot_read_unavailable(_read_error_label(error))

    async def _reconcile_spot_trigger_unknown(
        self,
        request: SpotTriggerRequest,
        *,
        identity: LogicalSubmissionIdentity,
        sent_at_seconds: Decimal,
        request_expiry_ms: int,
    ) -> SpotTriggerSubmission:
        candidates: list[Mapping[str, object]] = []
        for status in ("open", "finished"):
            candidates.extend(
                await self._list_spot_price_orders(
                    status=status,
                    market=request.market,
                )
            )
        matches = [
            item
            for item in candidates
            if _matches_spot_trigger_request(
                item,
                request,
                sent_at_seconds=sent_at_seconds,
                request_expiry_ms=request_expiry_ms,
            )
        ]
        if len(matches) != 1:
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.AMBIGUOUS,
                parent_id=None,
                child_order_id=None,
            )
        return await self._resolve_spot_trigger_parent(
            matches[0],
            request,
            identity=identity,
        )

    async def _list_spot_price_orders(
        self,
        *,
        status: str,
        market: str,
    ) -> list[Mapping[str, object]]:
        records: list[Mapping[str, object]] = []
        offset = 0
        for _ in range(_MAX_PAGES):
            response = await self.request(
                "/spot/price_orders",
                query=(
                    f"status={status}&market={market}&account=normal"
                    f"&limit={_PAGE_SIZE}&offset={offset}"
                ),
            )
            page = _sequence(response.payload)
            if len(page) > _PAGE_SIZE:
                raise GateApiError("spot_price_order_page_size_exceeded")
            records.extend(_mapping(item) for item in page)
            if len(page) < _PAGE_SIZE:
                return records
            offset += _PAGE_SIZE
        raise GateApiError("spot_price_order_pagination_limit_exceeded")

    async def _resolve_spot_trigger_parent(
        self,
        parent: Mapping[str, object],
        request: SpotTriggerRequest,
        *,
        identity: LogicalSubmissionIdentity,
    ) -> SpotTriggerSubmission:
        _validate_spot_trigger_request(request, identity)
        parent_id = _identifier(parent, "id_string", "id")
        if not _spot_trigger_projection_matches(parent, request):
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.AMBIGUOUS,
                parent_id=parent_id,
                child_order_id=None,
            )
        status = parent.get("status")
        child_id = _optional_identifier(parent.get("fired_order_id"))
        if status == "open" and child_id is None:
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.PARENT_OPEN,
                parent_id=parent_id,
                child_order_id=None,
                parent_status="open",
            )
        if status in {"cancelled", "failed", "expired"} and child_id is None:
            return SpotTriggerSubmission(
                state=SpotTriggerReconciliationState.FAILED,
                parent_id=parent_id,
                child_order_id=None,
                parent_status=status,
            )
        if status == "finish" and child_id is not None:
            child = await self._resolve_spot_trigger_child(
                child_id,
                request,
                identity=identity,
            )
            state = {
                SpotOrderReconciliationState.ORDER_OPEN: (
                    SpotTriggerReconciliationState.CHILD_OPEN
                ),
                SpotOrderReconciliationState.RECONCILED: (
                    SpotTriggerReconciliationState.RECONCILED
                ),
                SpotOrderReconciliationState.FAILED: (
                    SpotTriggerReconciliationState.FAILED
                ),
            }.get(
                child.state,
                SpotTriggerReconciliationState.AMBIGUOUS,
            )
            return SpotTriggerSubmission(
                state=state,
                parent_id=parent_id,
                child_order_id=child_id,
                parent_status="finish",
                child=child,
            )
        return SpotTriggerSubmission(
            state=SpotTriggerReconciliationState.AMBIGUOUS,
            parent_id=parent_id,
            child_order_id=child_id,
            parent_status=status if isinstance(status, str) else None,
        )

    async def _resolve_spot_trigger_child(
        self,
        child_id: str,
        request: SpotTriggerRequest,
        *,
        identity: LogicalSubmissionIdentity,
    ) -> SpotOrderSubmission:
        response = await self.request(
            f"/spot/orders/{child_id}",
            query=f"currency_pair={request.market}&account=spot",
        )
        observed = _mapping(response.payload)
        if _identifier(observed, "id", "id") != child_id:
            raise GateApiError("child_identifier_mismatch")
        exact_child = (
            observed.get("currency_pair") == request.market
            and observed.get("type") == "market"
            and observed.get("account") == "spot"
            and observed.get("side") == "sell"
            and observed.get("text") == "api"
            and _normalized_decimal(observed.get("amount")) == request.amount
            and _normalized_decimal(observed.get("price")) == Decimal(0)
            and observed.get("time_in_force") == "ioc"
        )
        status = observed.get("status")
        finish_as = _optional_status(observed.get("finish_as"))
        if (
            not exact_child
            or status not in {"open", "closed", "cancelled"}
            or (
                status in {"closed", "cancelled"}
                and finish_as is None
            )
        ):
            return SpotOrderSubmission(
                state=SpotOrderReconciliationState.AMBIGUOUS,
                order_id=child_id,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        amount = _required_order_decimal(
            observed.get("amount"),
            "valid_spot_order_amount_required",
        )
        left = _required_order_decimal(
            observed.get("left"),
            "valid_spot_order_left_required",
        )
        filled_total = _required_order_decimal(
            observed.get("filled_total"),
            "valid_spot_filled_total_required",
        )
        rebated_fee = _required_order_decimal(
            observed.get("rebated_fee"),
            "valid_spot_rebated_fee_required",
        )
        rebated_fee_currency = observed.get("rebated_fee_currency")
        if (
            rebated_fee < 0
            or not isinstance(rebated_fee_currency, str)
            or _CURRENCY.fullmatch(rebated_fee_currency) is None
        ):
            raise GateApiError("valid_spot_rebate_required")
        fills = await self._list_spot_fills(
            currency_pair=request.market,
            order_id=child_id,
            side=OrderSide.SELL,
            limit_price=None,
        )
        if fills is None:
            return SpotOrderSubmission(
                state=SpotOrderReconciliationState.AMBIGUOUS,
                order_id=child_id,
                status=status,
                finish_as=finish_as,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        filled_base = sum((fill.amount for fill in fills), start=Decimal(0))
        filled_quote = sum(
            (fill.deal for fill in fills if fill.deal is not None),
            start=Decimal(0),
        )
        authoritative = (
            amount == request.amount
            and Decimal(0) <= left <= amount
            and filled_total >= 0
            and filled_base == amount - left
            and filled_quote == filled_total
        )
        if not authoritative:
            state = SpotOrderReconciliationState.AMBIGUOUS
        elif status == "open":
            state = SpotOrderReconciliationState.ORDER_OPEN
        elif status == "closed" and finish_as == "filled" and left.is_zero() and fills:
            state = SpotOrderReconciliationState.RECONCILED
        else:
            state = SpotOrderReconciliationState.FAILED
        return SpotOrderSubmission(
            state=state,
            order_id=child_id,
            fill_ids=tuple(fill.fill_id for fill in fills),
            status=status,
            finish_as=finish_as,
            fills=fills,
            order_amount=amount,
            order_left=left,
            filled_base=filled_base,
            filled_quote=filled_quote,
            rebated_fee=rebated_fee,
            rebated_fee_currency=rebated_fee_currency,
            outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
        )

    async def _list_spot_orders(
        self,
        *,
        status: str,
        currency_pair: str,
    ) -> list[Mapping[str, object]]:
        records: list[Mapping[str, object]] = []
        for page_number in range(1, _MAX_PAGES + 1):
            response = await self.request(
                "/spot/orders",
                query=(
                    f"currency_pair={currency_pair}&status={status}"
                    f"&page={page_number}&limit={_PAGE_SIZE}&account=spot"
                ),
            )
            page = _sequence(response.payload)
            if len(page) > _PAGE_SIZE:
                raise GateApiError("spot_order_page_size_exceeded")
            records.extend(_mapping(item) for item in page)
            if len(page) < _PAGE_SIZE:
                return records
        raise GateApiError("spot_order_pagination_limit_exceeded")

    async def _resolve_spot_order(
        self,
        observed: Mapping[str, object],
        requested: SpotOrder,
        *,
        identity: LogicalSubmissionIdentity,
    ) -> SpotOrderSubmission:
        order_id = _identifier(observed, "id", "id")
        status = observed.get("status")
        if not isinstance(status, str) or status not in ("open", "closed", "cancelled"):
            raise GateApiError("spot_order_status_required")
        finish_as = _optional_status(observed.get("finish_as"))
        amount = _required_order_decimal(
            observed.get("amount"),
            "valid_spot_order_amount_required",
        )
        left = _required_order_decimal(
            observed.get("left"),
            "valid_spot_order_left_required",
        )
        filled_total = _required_order_decimal(
            observed.get("filled_total"),
            "valid_spot_filled_total_required",
        )
        rebated_fee = _required_order_decimal(
            observed.get("rebated_fee"),
            "valid_spot_rebated_fee_required",
        )
        rebated_fee_currency = observed.get("rebated_fee_currency")
        if (
            rebated_fee < 0
            or not isinstance(rebated_fee_currency, str)
            or _CURRENCY.fullmatch(rebated_fee_currency) is None
        ):
            raise GateApiError("valid_spot_rebate_required")
        fills = await self._list_spot_fills(
            currency_pair=requested.symbol,
            order_id=order_id,
            side=identity.submission.side,
            limit_price=requested.price,
        )
        if fills is None:
            return SpotOrderSubmission(
                state=SpotOrderReconciliationState.AMBIGUOUS,
                order_id=order_id,
                status=status,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
                rebated_fee=rebated_fee,
                rebated_fee_currency=rebated_fee_currency,
            )
        filled_base = sum((fill.amount for fill in fills), start=Decimal(0))
        filled_quote = sum(
            (
                fill.deal
                for fill in fills
                if fill.deal is not None
            ),
            start=Decimal(0),
        )
        authoritative = (
            amount == requested.amount
            and Decimal(0) <= left <= amount
            and filled_total >= 0
            and filled_base == amount - left
            and filled_quote == filled_total
        )
        if not authoritative:
            state = SpotOrderReconciliationState.AMBIGUOUS
        elif status == "open":
            state = SpotOrderReconciliationState.ORDER_OPEN
        elif status == "closed":
            state = (
                SpotOrderReconciliationState.RECONCILED
                if left.is_zero() and bool(fills)
                else SpotOrderReconciliationState.AMBIGUOUS
            )
        else:
            state = SpotOrderReconciliationState.FAILED
        snapshot: GateAuthoritativeOrderSnapshot | None = None
        outcome = GateSubmissionOutcome.SUBMISSION_UNKNOWN
        if state is SpotOrderReconciliationState.ORDER_OPEN:
            venue_state = (
                VenueOrderState.WORKING
                if filled_base.is_zero()
                else VenueOrderState.PARTIALLY_FILLED
            )
            outcome = (
                GateSubmissionOutcome.RECONCILED_OPEN
                if filled_base.is_zero()
                else GateSubmissionOutcome.RECONCILED_PARTIAL
            )
        elif state is SpotOrderReconciliationState.RECONCILED:
            venue_state = VenueOrderState.FILLED
            outcome = GateSubmissionOutcome.RECONCILED_TERMINAL
        elif state is SpotOrderReconciliationState.FAILED and authoritative:
            venue_state = VenueOrderState.CANCELLED
            outcome = GateSubmissionOutcome.RECONCILED_TERMINAL
        else:
            venue_state = None
        if venue_state is not None:
            snapshot = GateAuthoritativeOrderSnapshot.build(
                gate_order_id=order_id,
                client_text=identity.client_text,
                venue_state=venue_state,
                requested_venue_quantity=amount,
                cumulative_venue_fill=filled_base,
                left_venue_quantity=left,
                fills=tuple(
                    NormalizedGateFill(
                        gate_trade_id=fill.fill_id,
                        quantity=fill.amount,
                        price=fill.price,
                        fee_amount=fill.fee,
                        fee_currency=fill.fee_currency,
                        event_time=fill.create_time,
                        liquidity_role=fill.role,
                    )
                    for fill in fills
                ),
                finish_as=(
                    finish_as
                    if finish_as is not None
                    else ("cancelled" if status == "cancelled" else None)
                ),
                observed_at=ensure_utc(self._clock()),
            )
        return SpotOrderSubmission(
            state=state,
            order_id=order_id,
            fill_ids=tuple(fill.fill_id for fill in fills),
            status=status,
            finish_as=finish_as,
            fills=fills,
            order_amount=amount,
            order_left=left,
            filled_base=filled_base,
            filled_quote=filled_quote,
            rebated_fee=rebated_fee,
            rebated_fee_currency=rebated_fee_currency,
            outcome=outcome,
            snapshot=snapshot,
        )

    async def _resolve_exact_spot_order_payload(
        self,
        observed: Mapping[str, object],
        requested: SpotOrder,
        *,
        identity: LogicalSubmissionIdentity,
        gate_order_id: str,
    ) -> SpotOrderSubmission:
        observed_id = _identifier(observed, "id", "id")
        if observed_id != gate_order_id:
            raise GateApiError("order_identifier_mismatch")
        if not _matches_spot_order_projection(
            observed,
            requested,
            client_text=identity.client_text,
        ):
            return SpotOrderSubmission(
                state=SpotOrderReconciliationState.AMBIGUOUS,
                order_id=gate_order_id,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        return await self._resolve_spot_order(
            observed,
            requested,
            identity=identity,
        )

    async def _read_exact_spot_order(
        self,
        requested: SpotOrder,
        *,
        identity: LogicalSubmissionIdentity,
        gate_order_id: str,
    ) -> SpotOrderSubmission:
        try:
            response = await self.request(
                f"/spot/orders/{gate_order_id}",
                query=f"currency_pair={requested.symbol}&account=spot",
            )
            observed = _mapping(response.payload)
            return await self._resolve_exact_spot_order_payload(
                observed,
                requested,
                identity=identity,
                gate_order_id=gate_order_id,
            )
        except (GateReadUnavailableError, GateSigningError) as error:
            return _spot_read_unavailable(_read_error_label(error))

    async def _list_spot_fills(
        self,
        *,
        currency_pair: str,
        order_id: str,
        side: OrderSide,
        limit_price: Decimal | None,
    ) -> tuple[SpotFill, ...] | None:
        fills: list[SpotFill] = []
        fill_ids: set[str] = set()
        for page_number in range(1, _MAX_PAGES + 1):
            response = await self.request(
                "/spot/my_trades",
                query=(
                    f"currency_pair={currency_pair}&order_id={order_id}"
                    f"&page={page_number}&limit={_PAGE_SIZE}&account=spot"
                ),
            )
            page = _sequence(response.payload)
            if len(page) > _PAGE_SIZE:
                raise GateApiError("spot_fill_page_size_exceeded")
            for payload in page:
                fill = _mapping(payload)
                fill_id = _optional_identifier(fill.get("id"))
                observed_order_id = _optional_identifier(fill.get("order_id"))
                amount = _normalized_decimal(fill.get("amount"))
                price = _normalized_decimal(fill.get("price"))
                create_time = _normalized_decimal(fill.get("create_time"))
                fee = _normalized_decimal(fill.get("fee"))
                deal = _normalized_decimal(fill.get("deal"))
                point_fee = _normalized_decimal(fill.get("point_fee"))
                gt_fee = _normalized_decimal(fill.get("gt_fee"))
                fee_currency = fill.get("fee_currency")
                observed_side = fill.get("side")
                role = fill.get("role")
                price_is_safe = isinstance(price, Decimal) and (
                    limit_price is None
                    or (side is OrderSide.BUY and price <= limit_price)
                    or (side is OrderSide.SELL and price >= limit_price)
                )
                if (
                    fill_id is None
                    or fill_id in fill_ids
                    or observed_order_id != order_id
                    or fill.get("currency_pair") != currency_pair
                    or observed_side != side.value.lower()
                    or amount is None
                    or amount <= 0
                    or price is None
                    or price <= 0
                    or not price_is_safe
                    or create_time is None
                    or create_time <= 0
                    or fee is None
                    or deal is None
                    or deal <= 0
                    or point_fee is None
                    or point_fee < 0
                    or gt_fee is None
                    or gt_fee < 0
                    or not isinstance(fee_currency, str)
                    or _CURRENCY.fullmatch(fee_currency) is None
                    or role not in {"maker", "taker"}
                ):
                    return None
                fill_ids.add(fill_id)
                fills.append(
                    SpotFill(
                        fill_id=fill_id,
                        order_id=order_id,
                        symbol=currency_pair,
                        side=side,
                        amount=amount,
                        price=price,
                        fee=fee,
                        fee_currency=fee_currency,
                        create_time=create_time,
                        deal=deal,
                        role=role,
                        point_fee=point_fee,
                        gt_fee=gt_fee,
                    )
                )
            if len(page) < _PAGE_SIZE:
                return tuple(fills)
        raise GateApiError("spot_fill_pagination_limit_exceeded")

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
        *,
        identity: LogicalSubmissionIdentity,
        economic_quantity: Decimal,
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
        submission = identity.submission
        common_truth = fill_total == size - left and all(
            fill.size.is_signed() == size.is_signed() for fill in fills
        )
        if submission.action is SubmissionAction.CREATE:
            truth = (
                common_truth
                and economic_quantity == submission.quantized_quantity == abs(size)
                and (position_size.is_zero() or position_size.is_signed() == size.is_signed())
                and abs(position_size) >= abs(fill_total)
            )
        elif requested.close:
            expected_fill = (
                economic_quantity if submission.side is OrderSide.BUY else -economic_quantity
            )
            expected_position = -expected_fill + fill_total
            truth = (
                size.is_zero()
                and left.is_zero()
                and economic_quantity == submission.quantized_quantity
                and abs(fill_total) <= economic_quantity
                and (fill_total.is_zero() or fill_total.is_signed() == expected_fill.is_signed())
                and all(fill.size.is_signed() == expected_fill.is_signed() for fill in fills)
                and position_size == expected_position
            )
        else:
            truth = (
                common_truth
                and (position_size.is_zero() or position_size.is_signed() != size.is_signed())
                and abs(position_size) >= abs(left)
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
        cumulative_fill = sum((abs(fill.size) for fill in fills), start=Decimal(0))
        left_quantity = economic_quantity - cumulative_fill
        snapshot: GateAuthoritativeOrderSnapshot | None = None
        outcome = GateSubmissionOutcome.SUBMISSION_UNKNOWN
        if state is FuturesOrderReconciliationState.ORDER_OPEN:
            venue_state = (
                VenueOrderState.WORKING
                if cumulative_fill.is_zero()
                else VenueOrderState.PARTIALLY_FILLED
            )
            outcome = (
                GateSubmissionOutcome.RECONCILED_OPEN
                if cumulative_fill.is_zero()
                else GateSubmissionOutcome.RECONCILED_PARTIAL
            )
        elif state is FuturesOrderReconciliationState.RECONCILED:
            venue_state = VenueOrderState.FILLED
            outcome = GateSubmissionOutcome.RECONCILED_TERMINAL
        elif state is FuturesOrderReconciliationState.FAILED and truth:
            venue_state = _terminal_futures_state(finish_as)
            outcome = GateSubmissionOutcome.RECONCILED_TERMINAL
        else:
            venue_state = None
        if venue_state is not None:
            snapshot = GateAuthoritativeOrderSnapshot.build(
                gate_order_id=order_id,
                client_text=identity.client_text,
                venue_state=venue_state,
                requested_venue_quantity=economic_quantity,
                cumulative_venue_fill=cumulative_fill,
                left_venue_quantity=left_quantity,
                fills=tuple(
                    NormalizedGateFill(
                        gate_trade_id=fill.fill_id,
                        quantity=abs(fill.size),
                        price=fill.price,
                        fee_amount=fill.fee,
                        fee_currency=fill.settle_currency,
                        event_time=fill.create_time,
                        close_quantity=fill.close_size,
                        liquidity_role=fill.role,
                        settle_currency=fill.settle_currency,
                    )
                    for fill in fills
                ),
                finish_as=finish_as,
                observed_at=ensure_utc(self._clock()),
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
            outcome=outcome,
            snapshot=snapshot,
        )

    async def _resolve_exact_futures_order_payload(
        self,
        observed: Mapping[str, object],
        requested: FuturesOrder,
        *,
        identity: LogicalSubmissionIdentity,
        economic_quantity: Decimal,
        gate_order_id: str,
    ) -> FuturesOrderSubmission:
        observed_id = _identifier(observed, "id_string", "id")
        if observed_id != gate_order_id:
            raise GateApiError("order_identifier_mismatch")
        if not _matches_futures_order_projection(observed, requested):
            return FuturesOrderSubmission(
                state=FuturesOrderReconciliationState.AMBIGUOUS,
                order_id=gate_order_id,
                outcome=GateSubmissionOutcome.SUBMISSION_UNKNOWN,
            )
        return await self._resolve_futures_order(
            observed,
            requested,
            identity=identity,
            economic_quantity=economic_quantity,
        )

    async def _read_exact_futures_order(
        self,
        requested: FuturesOrder,
        *,
        identity: LogicalSubmissionIdentity,
        economic_quantity: Decimal,
        gate_order_id: str,
    ) -> FuturesOrderSubmission:
        try:
            response = await self.request(
                f"/futures/usdt/orders/{gate_order_id}"
            )
            observed = _mapping(response.payload)
            return await self._resolve_exact_futures_order_payload(
                observed,
                requested,
                identity=identity,
                economic_quantity=economic_quantity,
                gate_order_id=gate_order_id,
            )
        except (GateReadUnavailableError, GateSigningError) as error:
            return _futures_read_unavailable(_read_error_label(error))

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
        child_response = await self.request(f"/futures/usdt/orders/{child_id}")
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
                fee = _required_order_decimal(fill.get("fee"), "valid_fill_fee_required")
                close_size = _normalized_decimal(fill.get("close_size"))
                if close_size is None:
                    close_size = Decimal(0)
                role = fill.get("role")
                if role is not None and role not in {"maker", "taker"}:
                    raise GateApiError("valid_fill_role_required")
                point_fee = _normalized_decimal(fill.get("point_fee"))
                if point_fee is None:
                    point_fee = Decimal(0)
                if point_fee < 0:
                    raise GateApiError("valid_fill_point_fee_required")
                fill_ids.add(fill_id)
                fills.append(
                    FuturesFill(
                        fill_id=fill_id,
                        order_id=child_id,
                        contract=contract,
                        size=size,
                        price=price,
                        fee=fee,
                        create_time=create_time,
                        close_size=close_size,
                        role=role,
                        point_fee=point_fee,
                        settle_currency="USDT",
                    )
                )
            if len(page) < _PAGE_SIZE:
                return tuple(fills)
            offset += _PAGE_SIZE
        raise GateApiError("fill_pagination_limit_exceeded")

    async def _read_position_size(self, contract: str) -> Decimal:
        response = await self.request(f"/futures/usdt/positions/{contract}")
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


def _futures_read_unavailable(error_label: str) -> FuturesOrderSubmission:
    return FuturesOrderSubmission(
        state=FuturesOrderReconciliationState.AMBIGUOUS,
        order_id=None,
        outcome=GateSubmissionOutcome.READ_UNAVAILABLE,
        error_label=error_label,
    )


def _spot_read_unavailable(error_label: str) -> SpotOrderSubmission:
    return SpotOrderSubmission(
        state=SpotOrderReconciliationState.AMBIGUOUS,
        order_id=None,
        outcome=GateSubmissionOutcome.READ_UNAVAILABLE,
        error_label=error_label,
    )


def _terminal_futures_state(finish_as: str | None) -> VenueOrderState:
    if finish_as == "filled":
        return VenueOrderState.FILLED
    if finish_as == "liquidated":
        return VenueOrderState.LIQUIDATED
    if finish_as == "auto_deleveraged":
        return VenueOrderState.AUTO_DELEVERAGED
    if finish_as in {
        "cancelled",
        "ioc",
        "reduce_only",
        "position_closed",
        "reduce_out",
        "stp",
    }:
        return VenueOrderState.CANCELLED
    return VenueOrderState.FAILED


def _response_error_label(response: GateHttpResponse) -> str | None:
    if not isinstance(response.payload, Mapping):
        return None
    label = response.payload.get("label")
    if not isinstance(label, str) or _ERROR_LABEL.fullmatch(label) is None:
        return None
    return label


def _read_error_label(error: GateReadUnavailableError | GateSigningError) -> str:
    if isinstance(error, GateReadUnavailableError):
        return error.error_label
    return "READ_SIGNING_UNAVAILABLE"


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
    return _matches_futures_order_projection(observed, requested)


def _matches_futures_order_projection(
    observed: Mapping[str, object],
    requested: FuturesOrder,
) -> bool:
    return (
        observed.get("contract") == requested.contract
        and observed.get("text") == requested.text
        and _normalized_decimal(observed.get("size")) == requested.size
        and _normalized_decimal(observed.get("price")) == requested.price
        and observed.get("tif") == requested.tif
        and observed.get("is_reduce_only") is requested.reduce_only
        and observed.get("is_close") is requested.close
    )


def _matches_spot_order(
    observed: Mapping[str, object],
    requested: SpotOrder,
    *,
    client_text: str,
    sent_at_seconds: Decimal,
    request_expiry_ms: int,
) -> bool:
    if not _matches_spot_identity_window(
        observed,
        client_text=client_text,
        sent_at_seconds=sent_at_seconds,
        request_expiry_ms=request_expiry_ms,
    ):
        return False
    return _matches_spot_order_projection(
        observed,
        requested,
        client_text=client_text,
    )


def _matches_spot_order_projection(
    observed: Mapping[str, object],
    requested: SpotOrder,
    *,
    client_text: str,
) -> bool:
    return (
        observed.get("currency_pair") == requested.symbol
        and observed.get("type") == "limit"
        and observed.get("account") == "spot"
        and observed.get("side") == requested.side.lower()
        and _normalized_decimal(observed.get("amount")) == requested.amount
        and _normalized_decimal(observed.get("price")) == requested.price
        and observed.get("time_in_force") == "gtc"
        and isinstance(observed.get("status"), str)
        and observed.get("status") in ("open", "closed", "cancelled")
    )


def _matches_spot_trigger_request(
    observed: Mapping[str, object],
    requested: SpotTriggerRequest,
    *,
    sent_at_seconds: Decimal,
    request_expiry_ms: int,
) -> bool:
    created = _normalized_decimal(observed.get("ctime"))
    if created is None:
        return False
    expiry_seconds = Decimal(request_expiry_ms) / Decimal(1_000)
    return (
        sent_at_seconds <= created <= expiry_seconds
        and _spot_trigger_projection_matches(observed, requested)
        and _optional_identifier(observed.get("id_string", observed.get("id")))
        is not None
    )


def _spot_trigger_projection_matches(
    observed: Mapping[str, object],
    requested: SpotTriggerRequest,
) -> bool:
    return _projected_equal(observed, requested.payload)


def _matches_spot_identity_window(
    observed: Mapping[str, object],
    *,
    client_text: str,
    sent_at_seconds: Decimal,
    request_expiry_ms: int,
) -> bool:
    created = _normalized_decimal(observed.get("create_time"))
    if created is None:
        return False
    expiry_seconds = Decimal(request_expiry_ms) / Decimal(1_000)
    if created < sent_at_seconds or created > expiry_seconds:
        return False
    return observed.get("text") == client_text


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


def _validate_spot_order(
    order: SpotOrder,
    identity: LogicalSubmissionIdentity,
) -> bytes:
    if not isinstance(order, SpotOrder):
        raise GateApiError("spot_order_required")
    _require_spot_pair(order.symbol)
    values = (
        order.amount,
        order.price,
        order.gross_quote,
        order.fee_quote,
        order.all_in_quote,
    )
    if (
        not isinstance(order.side, str)
        or order.side not in (OrderSide.BUY.value, OrderSide.SELL.value)
        or any(not isinstance(value, Decimal) or not value.is_finite() for value in values)
        or order.amount <= 0
        or order.price <= 0
        or order.gross_quote <= 0
        or order.fee_quote < 0
        or order.all_in_quote <= 0
        or order.gross_quote != order.amount * order.price
        or order.all_in_quote != order.gross_quote + order.fee_quote
    ):
        raise GateApiError("valid_spot_order_economics_required")
    if not isinstance(identity, LogicalSubmissionIdentity):
        raise GateApiError("logical_submission_identity_required")
    validate_ordinary_client_text(identity.client_text, identity)
    submission = identity.submission
    safe_spot_action = (
        submission.action is SubmissionAction.CREATE
        or (
            submission.action is SubmissionAction.CLOSE
            and submission.leg_type is OrderLegType.TARGET
            and submission.side is OrderSide.SELL
        )
    )
    if (
        submission.environment is not Environment.TESTNET
        or not safe_spot_action
        or submission.side.value != order.side
        or submission.quantized_price != order.price
        or submission.quantized_quantity != order.amount
    ):
        raise GateApiError("logical_spot_order_identity_mismatch")
    try:
        return json.dumps(
            {
                "text": identity.client_text,
                "currency_pair": order.symbol,
                "type": "limit",
                "account": "spot",
                "side": order.side.lower(),
                "amount": _decimal_text(order.amount),
                "price": _decimal_text(order.price),
                "time_in_force": "gtc",
                "auto_borrow": False,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except TypeError, ValueError, UnicodeError:
        raise GateApiError("valid_spot_order_body_required") from None


def _validate_spot_trigger_request(
    request: SpotTriggerRequest,
    identity: LogicalSubmissionIdentity,
) -> bytes:
    if not isinstance(request, SpotTriggerRequest):
        raise GateApiError("spot_trigger_request_required")
    _require_spot_pair(request.market)
    if not isinstance(identity, LogicalSubmissionIdentity):
        raise GateApiError("logical_submission_identity_required")
    validate_ordinary_client_text(identity.client_text, identity)
    submission = identity.submission
    if (
        submission.environment is not Environment.TESTNET
        or submission.leg_type is not OrderLegType.STOP
        or submission.action is not SubmissionAction.CLOSE
        or submission.side is not OrderSide.SELL
        or submission.quantized_price != request.trigger_price
        or submission.quantized_quantity != request.amount
    ):
        raise GateApiError("logical_spot_trigger_identity_mismatch")
    try:
        return request.body
    except GateContractError:
        raise
    except Exception:
        raise GateApiError("valid_spot_trigger_body_required") from None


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


def _require_spot_pair(currency_pair: str) -> None:
    if not isinstance(currency_pair, str) or _SPOT_PAIR.fullmatch(currency_pair) is None:
        raise GateMarketError("exact_usdt_spot_pair_required")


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


def _reconciliation_sent_at(sent_at: datetime, request_expiry_ms: int) -> Decimal:
    try:
        ensure_utc(sent_at)
    except TypeError, ValueError:
        raise GateApiError("utc_sent_at_required") from None
    sent_at_ms = int(sent_at.timestamp()) * 1_000 + sent_at.microsecond // 1_000
    if (
        isinstance(request_expiry_ms, bool)
        or not isinstance(request_expiry_ms, int)
        or request_expiry_ms <= sent_at_ms
    ):
        raise GateApiError("future_request_expiry_ms_required")
    return Decimal(int(sent_at.timestamp()))


def _decimal_text(value: Decimal) -> str:
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text
