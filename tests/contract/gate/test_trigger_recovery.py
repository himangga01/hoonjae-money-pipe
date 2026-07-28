"""Gate trigger parent/child/fill identity and unknown-outcome recovery contracts."""

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import OrderLegType, OrderSide, SubmissionAction
from money_pipe.exchange.gate.client import (
    GateApiError,
    GateDefinitiveRejectionError,
    GateRestClient,
)
from money_pipe.exchange.gate.market import GateMarketError
from money_pipe.exchange.gate.models import (
    FuturesOrder,
    FuturesOrderReconciliationState,
    GateContractError,
    GateHttpRequest,
    GateHttpResponse,
    GateTransport,
    ReduceOnlyOrder,
    TriggerReconciliationState,
    TriggerRequest,
)
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.execution.identity import (
    LogicalSubmission,
    LogicalSubmissionIdentity,
    LogicalSubmissionRegistry,
)
from money_pipe.execution.gate_result import GateSubmissionOutcome, VenueOrderState

NOW = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
EXPIRY_MS = int(NOW.timestamp() * 1_000) + 30_000
ORDER_CAPABILITY = _mint_order_authority()


class TriggerTransport(GateTransport):
    def __init__(self, outcomes: Iterable[GateHttpResponse | Exception]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[GateHttpRequest] = []

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class AdvancingClock:
    def __init__(self, *values: datetime) -> None:
        self.values = list(values)

    def __call__(self) -> datetime:
        return self.values.pop(0)


def trigger_request(*, signed_size: str = "-2", trigger_price: str = "64000.1") -> TriggerRequest:
    return TriggerRequest.stop(
        contract="BTC_USDT",
        signed_size=signed_size,
        trigger_price=trigger_price,
        position="LONG",
        expiration_seconds=86_400,
    )


def parent_payload(
    request: TriggerRequest,
    parent_id: str,
    *,
    create_time: object | None = None,
    status: str = "open",
    finish_as: str | None = None,
    trade_id: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id_string": parent_id,
        "status": status,
        "create_time": int(NOW.timestamp()) if create_time is None else create_time,
        "initial": request.payload["initial"],
        "trigger": request.payload["trigger"],
        "order_type": request.payload["order_type"],
        "pos_margin_mode": request.payload["pos_margin_mode"],
        # Gate does not document this field. A wrong value must be ignored, not trusted.
        "request_fingerprint": "not-a-venue-contract-field",
    }
    if finish_as is not None:
        payload["finish_as"] = finish_as
    if trade_id is not None:
        payload["trade_id"] = trade_id
    return payload


def child_payload(
    child_id: str,
    *,
    status: str = "finished",
    finish_as: str = "filled",
    size: str = "-2",
    left: str = "0",
) -> dict[str, object]:
    return {
        "id_string": child_id,
        "contract": "BTC_USDT",
        "status": status,
        "finish_as": finish_as,
        "size": size,
        "left": left,
        "is_close": False,
        "is_reduce_only": True,
    }


def fill_payload(fill_id: int, child_id: str) -> dict[str, object]:
    return {
        "id": fill_id,
        "contract": "BTC_USDT",
        "order_id": child_id,
        "create_time": NOW.timestamp() + 0.125,
        "size": "-2",
        "price": "63999.9",
        "fee": "0.125",
    }


def position_payload(*, size: str = "0") -> dict[str, object]:
    return {
        "contract": "BTC_USDT",
        "size": size,
        "update_time": NOW.timestamp() + 0.25,
    }


def order_identity(
    *,
    action: SubmissionAction = SubmissionAction.CLOSE,
    side: OrderSide = OrderSide.SELL,
    price: str | None = "64000",
    quantity: str = "2",
) -> LogicalSubmissionIdentity:
    return LogicalSubmissionRegistry().register(
        LogicalSubmission(
            environment=Environment.TESTNET,
            hashed_subaccount="sha256:" + "a" * 64,
            intent_id="018f1e2d-3c4b-7a69-8f01-23456789abcd",
            leg_type=OrderLegType.STOP,
            leg_index=0,
            protection_generation=2,
            exit_attempt_sequence=1,
            action=action,
            side=side,
            quantized_price=None if price is None else Decimal(price),
            quantized_quantity=Decimal(quantity),
        )
    )


def futures_order(identity: LogicalSubmissionIdentity | None = None) -> FuturesOrder:
    resolved = order_identity() if identity is None else identity
    return FuturesOrder(
        contract="BTC_USDT",
        size=Decimal("-2"),
        price=Decimal("64000"),
        text=resolved.client_text,
        tif="gtc",
        reduce_only=True,
        close=False,
    )


def create_order_identity(*, side: OrderSide) -> LogicalSubmissionIdentity:
    return LogicalSubmissionRegistry().register(
        LogicalSubmission(
            environment=Environment.TESTNET,
            hashed_subaccount="sha256:" + "a" * 64,
            intent_id="018f1e2d-3c4b-7a69-8f01-23456789abcd",
            leg_type=OrderLegType.ENTRY,
            leg_index=0,
            protection_generation=None,
            exit_attempt_sequence=None,
            action=SubmissionAction.CREATE,
            side=side,
            quantized_price=Decimal("64000"),
            quantized_quantity=Decimal("2"),
        )
    )


def create_futures_order(identity: LogicalSubmissionIdentity) -> FuturesOrder:
    size = Decimal("2") if identity.submission.side is OrderSide.BUY else Decimal("-2")
    return FuturesOrder(
        contract="BTC_USDT",
        size=size,
        price=Decimal("64000"),
        text=identity.client_text,
    )


def observed_futures_order(
    identity: LogicalSubmissionIdentity,
    order: FuturesOrder,
    *,
    status: str,
    left: str,
) -> dict[str, object]:
    return {
        "id_string": "99887766",
        "contract": order.contract,
        "create_time": NOW.timestamp() + 0.125,
        "status": status,
        "finish_as": "" if status == "open" else "filled",
        "size": str(order.size),
        "left": left,
        "price": str(order.price),
        "text": identity.client_text,
        "tif": order.tif,
        "is_reduce_only": order.reduce_only,
        "is_close": order.close,
    }


def ordinary_order_payload(
    identity: LogicalSubmissionIdentity,
    order_id: str,
    *,
    status: str = "finished",
    finish_as: str = "filled",
    left: str = "0",
) -> dict[str, object]:
    return {
        "id_string": order_id,
        "contract": "BTC_USDT",
        "create_time": NOW.timestamp() + 0.125,
        "status": status,
        "finish_as": finish_as,
        "size": "-2",
        "left": left,
        "price": "64000",
        "text": identity.client_text,
        "tif": "gtc",
        "is_reduce_only": True,
        "is_close": False,
    }


def client(
    outcomes: Iterable[GateHttpResponse | Exception],
    *,
    now: datetime = NOW,
) -> tuple[GateRestClient, TriggerTransport]:
    transport = TriggerTransport(outcomes)
    return (
        GateRestClient(
            api_key="test-key",
            api_secret=b"test-secret",
            transport=transport,
            clock=lambda: now,
        ),
        transport,
    )


@pytest.mark.contract
def test_decimal_trigger_uses_amount_while_integer_trigger_uses_size() -> None:
    integer = trigger_request(signed_size="-2")
    decimal = trigger_request(signed_size="-1.25")

    assert integer.payload["initial"] == {
        "contract": "BTC_USDT",
        "size": -2,
        "price": "0",
        "reduce_only": True,
    }
    assert decimal.payload["initial"] == {
        "contract": "BTC_USDT",
        "amount": "-1.25",
        "price": "0",
        "reduce_only": True,
    }


@pytest.mark.contract
async def test_parent_child_and_terminal_fill_are_verified_separately() -> None:
    request = trigger_request()
    gate, transport = client(
        [
            GateHttpResponse(status_code=201, payload={"id": 1432329, "id_string": "1432329"}),
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=[fill_payload(7001, "99887766")]),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )

    created = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )
    assert created.parent_id is not None
    resolved = await gate.resolve_trigger(created.parent_id)

    assert created.state is TriggerReconciliationState.SUBMITTED
    assert created.parent_id == "1432329"
    assert created.child_trade_id is None
    assert resolved.state is TriggerReconciliationState.RECONCILED
    assert resolved.parent_id == "1432329"
    assert resolved.child_trade_id == "99887766"
    assert resolved.fill_ids == ("7001",)
    assert resolved.fills[0].fee == Decimal("0.125")
    assert [item.path for item in transport.requests[-3:]] == [
        "/futures/usdt/orders/99887766",
        "/futures/usdt/my_trades",
        "/futures/usdt/positions/BTC_USDT",
    ]


@pytest.mark.contract
@pytest.mark.parametrize("status_code", [408, 429, 500, 503])
async def test_ambiguous_http_status_transitions_to_reconciliation(status_code: int) -> None:
    request = trigger_request()
    gate, transport = client(
        [
            GateHttpResponse(status_code=status_code, payload={"label": "UNKNOWN"}),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is TriggerReconciliationState.AMBIGUOUS
    assert result.replacement_allowed is False
    assert sum(item.method == "POST" for item in transport.requests) == 1
    assert [item.query for item in transport.requests[1:]] == [
        "status=open&contract=BTC_USDT&limit=100&offset=0",
        "status=finished&contract=BTC_USDT&limit=100&offset=0",
    ]


@pytest.mark.contract
async def test_unambiguous_client_error_is_rejected_without_reconciliation() -> None:
    request = trigger_request()
    gate, transport = client(
        [GateHttpResponse(status_code=400, payload={"label": "INVALID_PARAM_VALUE"})]
    )

    with pytest.raises(GateDefinitiveRejectionError, match="gate_request_rejected"):
        await gate.create_trigger(
            request,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )
    assert len(transport.requests) == 1


@pytest.mark.contract
@pytest.mark.parametrize(
    ("trigger", "error_code"),
    [
        (replace(trigger_request(), contract="BTC_USDC"), "exact_usdt_contract_required"),
        (replace(trigger_request(), position="FLAT"), "closed_position_direction_required"),
        (
            replace(trigger_request(), position={}),  # type: ignore[arg-type]
            "closed_position_direction_required",
        ),
        (replace(trigger_request(), signed_size="invalid"), "valid_trigger_decimal_required"),
        (replace(trigger_request(), signed_size="0"), "valid_trigger_request_required"),
        (replace(trigger_request(), trigger_price="0"), "valid_trigger_request_required"),
        (replace(trigger_request(), signed_size="2"), "non_reversing_trigger_size_required"),
        (
            replace(trigger_request(), signed_size={}),  # type: ignore[arg-type]
            "valid_trigger_decimal_required",
        ),
    ],
)
async def test_invalid_trigger_requests_fail_before_transport(
    trigger: TriggerRequest,
    error_code: str,
) -> None:
    gate, transport = client([])
    with pytest.raises((GateApiError, GateMarketError), match=error_code):
        await gate.create_trigger(
            trigger,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )
    assert transport.requests == []


@pytest.mark.contract
def test_malformed_trigger_payload_property_raises_stable_contract_error() -> None:
    malformed = replace(trigger_request(), signed_size={})  # type: ignore[arg-type]
    with pytest.raises(GateContractError, match="valid_trigger_payload_required"):
        _ = malformed.payload


@pytest.mark.contract
@pytest.mark.parametrize(
    "create_time",
    [int(NOW.timestamp()), NOW.timestamp() + 0.125, str(NOW.timestamp() + 0.125)],
)
async def test_timeout_matches_canonical_projection_and_normalizes_seconds_timestamp(
    create_time: object,
) -> None:
    request = trigger_request()
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[
                    parent_payload(
                        request,
                        "1432329",
                        create_time=create_time,
                        status="finished",
                        finish_as="succeeded",
                        trade_id="99887766",
                    )
                ],
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=[fill_payload(7001, "99887766")]),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is TriggerReconciliationState.RECONCILED
    assert result.parent_id == "1432329"
    assert result.child_trade_id == "99887766"
    assert result.replacement_allowed is False


@pytest.mark.contract
async def test_integer_create_time_matches_fractional_local_send_second() -> None:
    request = trigger_request()
    fractional_now = NOW.replace(microsecond=123_000)
    expiry_ms = int(fractional_now.timestamp() * 1_000) + 30_000
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=[
                    parent_payload(
                        request,
                        "1432329",
                        create_time=int(fractional_now.timestamp()),
                    )
                ],
            ),
            GateHttpResponse(status_code=200, payload=[]),
        ],
        now=fractional_now,
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=expiry_ms,
    )
    assert result.state is TriggerReconciliationState.PARENT_OPEN


@pytest.mark.contract
async def test_submission_timestamp_and_recovery_window_share_one_clock_observation() -> None:
    request = trigger_request()
    first = NOW.replace(microsecond=999_000)
    next_second = datetime.fromtimestamp(first.timestamp() + 0.002, tz=UTC)
    transport = TriggerTransport(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=[
                    parent_payload(
                        request,
                        "1432329",
                        create_time=int(first.timestamp()),
                    )
                ],
            ),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )
    gate = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=AdvancingClock(first, next_second, next_second, next_second),
    )
    expiry_ms = int(first.timestamp() * 1_000) + 30_000

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=expiry_ms,
    )

    assert result.state is TriggerReconciliationState.PARENT_OPEN
    assert transport.requests[0].headers["Timestamp"] == str(int(first.timestamp()))


@pytest.mark.contract
async def test_parent_outside_send_window_does_not_match() -> None:
    request = trigger_request()
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=[
                    parent_payload(
                        request,
                        "1432329",
                        create_time=NOW.timestamp() - 1,
                    )
                ],
            ),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )
    assert result.state is TriggerReconciliationState.AMBIGUOUS


@pytest.mark.contract
@pytest.mark.parametrize("malformation", ["create_time", "initial"])
async def test_malformed_canonical_parent_projection_is_ignored(malformation: str) -> None:
    request = trigger_request()
    candidate = parent_payload(request, "1432329")
    candidate[malformation] = True if malformation == "create_time" else "not-a-mapping"
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[candidate]),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )
    assert result.state is TriggerReconciliationState.AMBIGUOUS


@pytest.mark.contract
async def test_multiple_projected_parent_matches_prohibit_replacement() -> None:
    request = trigger_request()
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[parent_payload(request, "1432329")]),
            GateHttpResponse(status_code=200, payload=[parent_payload(request, "1432330")]),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is TriggerReconciliationState.AMBIGUOUS
    assert result.parent_id is None
    assert result.replacement_allowed is False
    assert sum(item.method == "POST" for item in transport.requests) == 1


@pytest.mark.contract
@pytest.mark.parametrize("finish_as", ["failed", "expired", "cancelled"])
async def test_finished_failed_or_expired_parent_is_not_successfully_reconciled(
    finish_as: str,
) -> None:
    request = trigger_request()
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[
                    parent_payload(
                        request,
                        "1432329",
                        status="finished",
                        finish_as=finish_as,
                    )
                ],
            ),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is TriggerReconciliationState.FAILED
    assert result.parent_finish_as == finish_as
    assert result.child_trade_id is None
    assert len(transport.requests) == 3


@pytest.mark.contract
async def test_finished_succeeded_parent_without_child_is_failed_not_reconciled() -> None:
    request = trigger_request()
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[
                    parent_payload(
                        request,
                        "1432329",
                        status="finished",
                        finish_as="succeeded",
                    )
                ],
            ),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )
    assert result.state is TriggerReconciliationState.FAILED


@pytest.mark.contract
async def test_open_parent_remains_pending_and_never_allows_replacement() -> None:
    request = trigger_request()
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[parent_payload(request, "1432329")]),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )
    assert result.state is TriggerReconciliationState.PARENT_OPEN
    assert result.replacement_allowed is False


@pytest.mark.contract
@pytest.mark.parametrize("status", ["inactive", "invalid"])
async def test_inactive_or_invalid_parent_is_failed(status: str) -> None:
    request = trigger_request()
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(request, "1432329", status=status),
            )
        ]
    )

    result = await gate.resolve_trigger("1432329")
    assert result.state is TriggerReconciliationState.FAILED


@pytest.mark.contract
@pytest.mark.parametrize(
    ("parent_changes", "error_code"),
    [
        ({"status": "unknown"}, "parent_status_required"),
        ({"status": "open", "trade_id": "99887766"}, "open_parent_child_present"),
        (
            {"status": "finished", "finish_as": "mystery"},
            "parent_finish_as_rejected",
        ),
    ],
)
async def test_parent_state_schema_mismatch_fails_closed(
    parent_changes: dict[str, object],
    error_code: str,
) -> None:
    request = trigger_request()
    parent = parent_payload(request, "1432329")
    parent.update(parent_changes)
    gate, _ = client([GateHttpResponse(status_code=200, payload=parent)])

    with pytest.raises(GateApiError, match=error_code):
        await gate.resolve_trigger("1432329")


@pytest.mark.contract
async def test_resolved_parent_identifier_must_equal_requested_identifier() -> None:
    request = trigger_request()
    gate, _ = client(
        [GateHttpResponse(status_code=200, payload=parent_payload(request, "1432330"))]
    )
    with pytest.raises(GateApiError, match="parent_identifier_mismatch"):
        await gate.resolve_trigger("1432329")


@pytest.mark.contract
async def test_child_identifier_mismatch_fails_closed() -> None:
    request = trigger_request()
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887767")),
        ]
    )

    with pytest.raises(GateApiError, match="child_identifier_mismatch"):
        await gate.resolve_trigger("1432329")


@pytest.mark.contract
@pytest.mark.parametrize(
    ("child_changes", "error_code"),
    [
        ({"contract": "ETH_USDT"}, "child_contract_mismatch"),
        ({"status": "unknown"}, "child_status_required"),
        ({"finish_as": ""}, "child_finish_as_required"),
    ],
)
async def test_child_state_schema_mismatch_fails_closed(
    child_changes: dict[str, object],
    error_code: str,
) -> None:
    request = trigger_request()
    child = child_payload("99887766")
    child.update(child_changes)
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child),
        ]
    )

    with pytest.raises(GateApiError, match=error_code):
        await gate.resolve_trigger("1432329")


@pytest.mark.contract
@pytest.mark.parametrize(
    ("initial", "error_code"),
    [
        ("not-a-mapping", "parent_initial_required"),
        ({"contract": 1}, "parent_contract_required"),
        ({"contract": "BTC_USDC"}, "parent_contract_required"),
    ],
)
async def test_parent_contract_schema_mismatch_fails_before_child_lookup(
    initial: object,
    error_code: str,
) -> None:
    request = trigger_request()
    parent = parent_payload(
        request,
        "1432329",
        status="finished",
        finish_as="succeeded",
        trade_id="99887766",
    )
    parent["initial"] = initial
    gate, transport = client([GateHttpResponse(status_code=200, payload=parent)])

    with pytest.raises(GateApiError, match=error_code):
        await gate.resolve_trigger("1432329")
    assert len(transport.requests) == 1


@pytest.mark.contract
async def test_terminal_child_without_authoritative_fill_is_failed() -> None:
    request = trigger_request()
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )

    result = await gate.resolve_trigger("1432329")
    assert result.state is TriggerReconciliationState.FAILED
    assert result.fill_ids == ()


@pytest.mark.contract
async def test_open_child_is_not_terminal_reconciliation() -> None:
    request = trigger_request()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(
                status_code=200,
                payload=child_payload(
                    "99887766",
                    status="open",
                    finish_as="",
                    left="-2",
                ),
            ),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=position_payload(size="2")),
        ]
    )

    result = await gate.resolve_trigger("1432329")
    assert result.state is TriggerReconciliationState.CHILD_OPEN
    assert len(transport.requests) == 4


@pytest.mark.contract
@pytest.mark.parametrize("finish_as", ["cancelled", "liquidated"])
async def test_nonfilled_terminal_child_is_failed_after_authoritative_reads(finish_as: str) -> None:
    request = trigger_request()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(
                status_code=200,
                payload=child_payload("99887766", finish_as=finish_as),
            ),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )

    result = await gate.resolve_trigger("1432329")
    assert result.state is TriggerReconciliationState.FAILED
    assert result.child_finish_as == finish_as
    assert len(transport.requests) == 4


@pytest.mark.contract
async def test_parent_scan_paginates_with_contract_filter() -> None:
    request = trigger_request()
    unrelated_request = trigger_request(trigger_price="63000.1")
    first_page = [parent_payload(unrelated_request, str(2000000 + index)) for index in range(100)]
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=first_page),
            GateHttpResponse(status_code=200, payload=[parent_payload(request, "1432329")]),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.create_trigger(
        request,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is TriggerReconciliationState.PARENT_OPEN
    assert [item.query for item in transport.requests[1:]] == [
        "status=open&contract=BTC_USDT&limit=100&offset=0",
        "status=open&contract=BTC_USDT&limit=100&offset=100",
        "status=finished&contract=BTC_USDT&limit=100&offset=0",
    ]


@pytest.mark.contract
async def test_child_fill_scan_paginates_and_validates_every_order_id() -> None:
    request = trigger_request()
    first_page = [
        {**fill_payload(7000 + index, "99887766"), "size": "-0.01"} for index in range(100)
    ]
    final_fill = {**fill_payload(8000, "99887766"), "size": "-1"}
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=first_page),
            GateHttpResponse(status_code=200, payload=[final_fill]),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )

    result = await gate.resolve_trigger("1432329")

    assert result.state is TriggerReconciliationState.RECONCILED
    assert len(result.fill_ids) == 101
    assert [item.query for item in transport.requests[-3:-1]] == [
        "contract=BTC_USDT&order=99887766&limit=100&offset=0",
        "contract=BTC_USDT&order=99887766&limit=100&offset=100",
    ]


@pytest.mark.contract
async def test_child_fill_identity_mismatch_fails_closed() -> None:
    request = trigger_request()
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=[fill_payload(7001, "99887767")]),
        ]
    )

    with pytest.raises(GateApiError, match="fill_order_identifier_mismatch"):
        await gate.resolve_trigger("1432329")


@pytest.mark.contract
@pytest.mark.parametrize(
    ("fills", "error_code"),
    [
        ([{**fill_payload(7001, "99887766"), "contract": "ETH_USDT"}], "fill_contract_mismatch"),
        (
            [fill_payload(7001, "99887766"), fill_payload(7001, "99887766")],
            "duplicate_fill_identifier",
        ),
        (
            [fill_payload(7000 + index, "99887766") for index in range(101)],
            "fill_page_size_exceeded",
        ),
    ],
)
async def test_fill_schema_and_page_mismatch_fail_closed(
    fills: list[dict[str, object]],
    error_code: str,
) -> None:
    request = trigger_request()
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=fills),
        ]
    )

    with pytest.raises(GateApiError, match=error_code):
        await gate.resolve_trigger("1432329")


@pytest.mark.contract
async def test_parent_page_larger_than_requested_limit_fails_closed() -> None:
    request = trigger_request()
    oversized = [parent_payload(request, str(3000000 + index)) for index in range(101)]
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=oversized),
        ]
    )

    with pytest.raises(GateApiError, match="price_order_page_size_exceeded"):
        await gate.create_trigger(
            request,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )


@pytest.mark.contract
async def test_open_child_reads_partial_fills_and_authoritative_position() -> None:
    request = trigger_request()
    partial_fill = {**fill_payload(7001, "99887766"), "size": "-1"}
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(
                status_code=200,
                payload=child_payload(
                    "99887766",
                    status="open",
                    finish_as="",
                    left="-1",
                ),
            ),
            GateHttpResponse(status_code=200, payload=[partial_fill]),
            GateHttpResponse(status_code=200, payload=position_payload(size="1")),
        ]
    )

    result = await gate.resolve_trigger("1432329")

    assert result.state is TriggerReconciliationState.CHILD_OPEN
    assert result.fill_ids == ("7001",)
    assert result.fills[0].size == -1
    assert result.order_size == -2
    assert result.order_left == -1
    assert result.position_size == 1
    assert [item.path for item in transport.requests[-2:]] == [
        "/futures/usdt/my_trades",
        "/futures/usdt/positions/BTC_USDT",
    ]


@pytest.mark.contract
@pytest.mark.parametrize("finish_as", ["cancelled", "ioc"])
async def test_cancelled_or_ioc_child_still_reads_fills_and_position(
    finish_as: str,
) -> None:
    request = trigger_request()
    partial_fill = {**fill_payload(7001, "99887766"), "size": "-0.5"}
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(
                status_code=200,
                payload=child_payload(
                    "99887766",
                    finish_as=finish_as,
                    left="-1.5",
                ),
            ),
            GateHttpResponse(status_code=200, payload=[partial_fill]),
            GateHttpResponse(status_code=200, payload=position_payload(size="1.5")),
        ]
    )

    result = await gate.resolve_trigger("1432329")

    assert result.state is TriggerReconciliationState.FAILED
    assert result.child_finish_as == finish_as
    assert result.fill_ids == ("7001",)
    assert result.position_size == Decimal("1.5")


@pytest.mark.contract
async def test_tiny_fill_cannot_reconcile_terminal_child_with_unaccounted_size() -> None:
    request = trigger_request()
    tiny_fill = {**fill_payload(7001, "99887766"), "size": "-0.001"}
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=[tiny_fill]),
            GateHttpResponse(status_code=200, payload=position_payload(size="1.999")),
        ]
    )

    result = await gate.resolve_trigger("1432329")

    assert result.state is TriggerReconciliationState.FAILED
    assert result.replacement_allowed is False
    assert result.fill_ids == ("7001",)


@pytest.mark.contract
@pytest.mark.parametrize(
    ("field", "value", "error_code"),
    [
        ("size", "NaN", "valid_fill_size_required"),
        ("size", "0", "valid_fill_size_required"),
        ("price", "Infinity", "valid_fill_price_required"),
        ("price", "0", "valid_fill_price_required"),
        ("create_time", "NaN", "valid_fill_time_required"),
        ("create_time", 0, "valid_fill_time_required"),
    ],
)
async def test_every_fill_field_is_finite_and_economically_valid(
    field: str,
    value: object,
    error_code: str,
) -> None:
    request = trigger_request()
    malformed = fill_payload(7001, "99887766")
    malformed[field] = value
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=[malformed]),
        ]
    )

    with pytest.raises(GateApiError, match=error_code):
        await gate.resolve_trigger("1432329")


@pytest.mark.contract
async def test_terminal_fill_requires_zero_remaining_position_for_full_close() -> None:
    request = trigger_request()
    gate, _ = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    request,
                    "1432329",
                    status="finished",
                    finish_as="succeeded",
                    trade_id="99887766",
                ),
            ),
            GateHttpResponse(status_code=200, payload=child_payload("99887766")),
            GateHttpResponse(status_code=200, payload=[fill_payload(7001, "99887766")]),
            GateHttpResponse(status_code=200, payload=position_payload(size="0")),
        ]
    )

    result = await gate.resolve_trigger("1432329")

    assert result.state is TriggerReconciliationState.RECONCILED
    assert result.order_size == Decimal("-2")
    assert result.order_left == 0
    assert result.position_size == 0


@pytest.mark.contract
@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
@pytest.mark.parametrize(
    "unknown_outcome",
    [TimeoutError(), GateHttpResponse(status_code=503, payload=None)],
)
@pytest.mark.parametrize(
    ("status", "left_magnitude", "fill_magnitude", "expected_state"),
    [
        ("open", "2", "0", FuturesOrderReconciliationState.ORDER_OPEN),
        ("open", "1.5", "0.5", FuturesOrderReconciliationState.ORDER_OPEN),
        ("finished", "0", "2", FuturesOrderReconciliationState.RECONCILED),
    ],
)
async def test_create_futures_unknown_reconciles_signed_zero_baseline_exposure(
    side: OrderSide,
    unknown_outcome: GateHttpResponse | Exception,
    status: str,
    left_magnitude: str,
    fill_magnitude: str,
    expected_state: FuturesOrderReconciliationState,
) -> None:
    identity = create_order_identity(side=side)
    order = create_futures_order(identity)
    sign = Decimal(1) if side is OrderSide.BUY else Decimal(-1)
    left = sign * Decimal(left_magnitude)
    fill = sign * Decimal(fill_magnitude)
    observed = observed_futures_order(
        identity,
        order,
        status=status,
        left=str(left),
    )
    open_page = [observed] if status == "open" else []
    finished_page = [observed] if status == "finished" else []
    fills = [] if fill.is_zero() else [{**fill_payload(7001, "99887766"), "size": str(fill)}]
    gate, transport = client(
        [
            unknown_outcome,
            GateHttpResponse(status_code=200, payload=open_page),
            GateHttpResponse(status_code=200, payload=finished_page),
            GateHttpResponse(status_code=200, payload=fills),
            GateHttpResponse(status_code=200, payload=position_payload(size=str(fill))),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is expected_state
    assert result.order_left == left
    assert result.position_size == fill
    assert sum(item.method == "POST" for item in transport.requests) == 1


@pytest.mark.contract
@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
async def test_create_reconciliation_accepts_position_from_prior_entry_legs(
    side: OrderSide,
) -> None:
    identity = create_order_identity(side=side)
    order = create_futures_order(identity)
    sign = Decimal(1) if side is OrderSide.BUY else Decimal(-1)
    observed = observed_futures_order(
        identity,
        order,
        status="open",
        left=str(sign * Decimal("1.5")),
    )
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[observed]),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[
                    {
                        **fill_payload(7001, "99887766"),
                        "size": str(sign * Decimal("0.5")),
                    }
                ],
            ),
            GateHttpResponse(
                status_code=200,
                payload=position_payload(size=str(sign * Decimal("2.5"))),
            ),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.ORDER_OPEN
    assert result.position_size == sign * Decimal("2.5")


@pytest.mark.contract
async def test_public_futures_reconcile_reads_persisted_identity_without_post() -> None:
    identity = create_order_identity(side=OrderSide.BUY)
    order = create_futures_order(identity)
    observed = observed_futures_order(
        identity,
        order,
        status="finished",
        left="0",
    )
    gate, transport = client(
        [
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=[observed]),
            GateHttpResponse(
                status_code=200,
                payload=[{**fill_payload(7001, "99887766"), "size": "2"}],
            ),
            GateHttpResponse(status_code=200, payload=position_payload(size="2")),
        ]
    )

    result = await gate.reconcile_futures_order(
        order,
        identity=identity,
        sent_at=NOW,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.RECONCILED
    assert result.order_id == "99887766"
    assert transport.requests
    assert all(request.method == "GET" for request in transport.requests)


@pytest.mark.contract
@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
@pytest.mark.parametrize(
    "unknown_outcome",
    [TimeoutError(), GateHttpResponse(status_code=503, payload=None)],
)
async def test_full_close_unknown_reconciles_identity_quantity_without_blind_retry(
    side: OrderSide,
    unknown_outcome: GateHttpResponse | Exception,
) -> None:
    identity = order_identity(action=SubmissionAction.CLOSE, side=side, quantity="2")
    order = ReduceOnlyOrder(
        contract="BTC_USDT",
        size=Decimal(0),
        price=Decimal("64000"),
        text=identity.client_text,
        side=side,
        economic_quantity=Decimal("2"),
        reduce_only=True,
        close=True,
    )
    fill_size = Decimal("2") if side is OrderSide.BUY else Decimal("-2")
    observed = {
        **observed_futures_order(
            identity,
            FuturesOrder(
                contract=order.contract,
                size=order.size,
                price=order.price,
                text=order.text,
                tif=order.tif,
                reduce_only=order.reduce_only,
                close=order.close,
            ),
            status="finished",
            left="0",
        ),
        "finish_as": "filled",
    }
    gate, transport = client(
        [
            unknown_outcome,
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=[observed]),
            GateHttpResponse(
                status_code=200,
                payload=[{**fill_payload(7001, "99887766"), "size": str(fill_size)}],
            ),
            GateHttpResponse(status_code=200, payload=position_payload(size="0")),
        ]
    )

    result = await gate.create_reduce_only_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.RECONCILED
    assert result.order_size == 0
    assert result.position_size == 0
    assert sum(item.method == "POST" for item in transport.requests) == 1


@pytest.mark.contract
@pytest.mark.parametrize(
    "unknown_outcome",
    [
        GateHttpResponse(status_code=408, payload=None),
        GateHttpResponse(status_code=429, payload=None),
        GateHttpResponse(status_code=503, payload=None),
        TimeoutError(),
        ConnectionError(),
    ],
)
async def test_ordinary_order_unknown_outcome_reconciles_without_blind_retry(
    unknown_outcome: GateHttpResponse | Exception,
) -> None:
    identity = order_identity()
    order = futures_order(identity)
    gate, transport = client(
        [
            unknown_outcome,
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[ordinary_order_payload(identity, "99887766")],
            ),
            GateHttpResponse(status_code=200, payload=[fill_payload(7001, "99887766")]),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.RECONCILED
    assert result.order_id == "99887766"
    assert result.fill_ids == ("7001",)
    assert result.position_size == 0
    assert sum(item.method == "POST" for item in transport.requests) == 1
    assert transport.requests[1].path == (
        f"/futures/usdt/orders/{identity.client_text}"
    )
    assert [item.query for item in transport.requests[1:3]] == [
        "",
        "status=finished&contract=BTC_USDT&limit=100&offset=0",
    ]


@pytest.mark.contract
async def test_unknown_post_followed_by_get_failure_is_not_rejected() -> None:
    identity = order_identity()
    order = futures_order(identity)
    gate, transport = client(
        [
            TimeoutError("private-post-detail"),
            GateHttpResponse(
                status_code=503,
                payload={"label": "SERVICE_UNAVAILABLE"},
            ),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.outcome is GateSubmissionOutcome.READ_UNAVAILABLE
    assert result.snapshot is None
    assert result.error_label == "SERVICE_UNAVAILABLE"
    assert [request.method for request in transport.requests] == ["POST", "GET"]
    assert transport.requests[1].path.endswith(f"/orders/{identity.client_text}")


@pytest.mark.contract
async def test_futures_unknown_post_looks_up_fixed_text_before_listing() -> None:
    identity = order_identity()
    order = futures_order(identity)
    observed = ordinary_order_payload(identity, "99887766")
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=observed),
            GateHttpResponse(status_code=200, payload=[fill_payload(7001, "99887766")]),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.outcome is GateSubmissionOutcome.RECONCILED_TERMINAL
    assert result.snapshot is not None
    assert result.snapshot.venue_state is VenueOrderState.FILLED
    assert transport.requests[1].path == (
        f"/futures/usdt/orders/{identity.client_text}"
    )
    assert all("status=" not in request.query for request in transport.requests[1:])


@pytest.mark.contract
async def test_duplicate_family_409_reconciles_existing_without_second_post() -> None:
    identity = order_identity()
    order = futures_order(identity)
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=409,
                payload={"label": "ORDER_EXISTS"},
            ),
            GateHttpResponse(
                status_code=200,
                payload=ordinary_order_payload(identity, "99887766"),
            ),
            GateHttpResponse(status_code=200, payload=[fill_payload(7001, "99887766")]),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.outcome is GateSubmissionOutcome.RECONCILED_TERMINAL
    assert sum(request.method == "POST" for request in transport.requests) == 1
    assert transport.requests[1].path.endswith(f"/orders/{identity.client_text}")


@pytest.mark.contract
async def test_order_not_found_never_allows_replacement() -> None:
    identity = order_identity()
    order = futures_order(identity)
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=404,
                payload={"label": "ORDER_NOT_FOUND"},
            ),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.outcome is GateSubmissionOutcome.READ_UNAVAILABLE
    assert result.error_label == "ORDER_NOT_FOUND"
    assert result.replacement_allowed is False
    assert sum(request.method == "POST" for request in transport.requests) == 1


@pytest.mark.contract
async def test_ordinary_open_order_recovery_reads_empty_fills_and_position() -> None:
    identity = order_identity()
    order = futures_order(identity)
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=[
                    ordinary_order_payload(
                        identity,
                        "99887766",
                        status="open",
                        finish_as="",
                        left="-2",
                    )
                ],
            ),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=position_payload(size="2")),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.ORDER_OPEN
    assert result.fill_ids == ()
    assert result.order_left == -2
    assert result.position_size == 2


@pytest.mark.contract
async def test_partial_reduce_only_reconciliation_accepts_larger_remaining_position() -> None:
    identity = order_identity()
    order = futures_order(identity)
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=[
                    ordinary_order_payload(
                        identity,
                        "99887766",
                        status="open",
                        finish_as="",
                        left="-1.5",
                    )
                ],
            ),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[{**fill_payload(7001, "99887766"), "size": "-0.5"}],
            ),
            GateHttpResponse(status_code=200, payload=position_payload(size="4.5")),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.ORDER_OPEN
    assert result.position_size == Decimal("4.5")


@pytest.mark.contract
async def test_ordinary_cancelled_partial_fill_keeps_authoritative_terminal_truth() -> None:
    identity = order_identity()
    order = futures_order(identity)
    partial_fill = {**fill_payload(7001, "99887766"), "size": "-0.5"}
    gate, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[
                    ordinary_order_payload(
                        identity,
                        "99887766",
                        finish_as="cancelled",
                        left="-1.5",
                    )
                ],
            ),
            GateHttpResponse(status_code=200, payload=[partial_fill]),
            GateHttpResponse(status_code=200, payload=position_payload(size="1.5")),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.FAILED
    assert result.finish_as == "cancelled"
    assert result.fill_ids == ("7001",)
    assert result.position_size == Decimal("1.5")


@pytest.mark.contract
async def test_ordinary_unknown_outcome_with_multiple_identity_matches_is_ambiguous() -> None:
    identity = order_identity()
    order = futures_order(identity)
    gate, transport = client(
        [
            GateHttpResponse(status_code=503, payload=None),
            GateHttpResponse(
                status_code=200,
                payload=[ordinary_order_payload(identity, "99887766", status="open", finish_as="")],
            ),
            GateHttpResponse(
                status_code=200,
                payload=[ordinary_order_payload(identity, "99887767")],
            ),
        ]
    )

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.AMBIGUOUS
    assert result.order_id is None
    assert result.replacement_allowed is False
    assert len(transport.requests) == 3


@pytest.mark.contract
async def test_ordinary_order_requires_validated_logical_identity_before_post() -> None:
    identity = order_identity()
    order = replace(futures_order(identity), text="t-h1" + "a" * 26)
    gate, transport = client([])

    with pytest.raises(GateMarketError, match="logical_client_text_mapping_mismatch"):
        await gate.create_futures_order(
            order,
            identity=identity,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )
    assert transport.requests == []


@pytest.mark.contract
async def test_ordinary_open_order_binds_create_identity_to_exact_wire_body() -> None:
    identity = order_identity(action=SubmissionAction.CREATE, side=OrderSide.BUY)
    order = FuturesOrder(
        contract="BTC_USDT",
        size=Decimal("2"),
        price=Decimal("64000"),
        text=identity.client_text,
    )
    gate, transport = client([GateHttpResponse(status_code=201, payload={"id_string": "99887766"})])

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.SUBMITTED
    assert transport.requests[0].body == (
        b'{"contract":"BTC_USDT","size":"2","price":"64000","text":"'
        + identity.client_text.encode("ascii")
        + b'","tif":"gtc","reduce_only":false,"close":false}'
    )


@pytest.mark.contract
def test_futures_order_dto_canonicalizes_any_signed_zero_wire_decimal() -> None:
    identity = order_identity(action=SubmissionAction.CREATE, side=OrderSide.BUY, price=None)
    signed_zero = Decimal("-0")
    assert signed_zero.is_zero()
    assert signed_zero.is_signed()

    order = FuturesOrder(
        contract="BTC_USDT",
        size=signed_zero,
        price=signed_zero,
        text=identity.client_text,
        tif="ioc",
    )

    assert order.body == (
        b'{"contract":"BTC_USDT","size":"0","price":"0","text":"'
        + identity.client_text.encode("ascii")
        + b'","tif":"ioc","reduce_only":false,"close":false}'
    )


@pytest.mark.contract
async def test_signed_zero_market_price_is_rejected_before_transport() -> None:
    identity = order_identity(action=SubmissionAction.CREATE, side=OrderSide.BUY, price=None)
    signed_zero = Decimal("-0")
    assert signed_zero.is_zero()
    assert signed_zero.is_signed()
    order = FuturesOrder(
        contract="BTC_USDT",
        size=Decimal("2"),
        price=signed_zero,
        text=identity.client_text,
        tif="ioc",
    )
    gate, transport = client([GateHttpResponse(status_code=201, payload={"id_string": "99887766"})])

    with pytest.raises(GateContractError, match="noncanonical_zero"):
        await gate.create_futures_order(
            order,
            identity=identity,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )
    assert transport.requests == []


@pytest.mark.contract
@pytest.mark.parametrize(
    ("action", "side", "reduce_only"),
    [
        (SubmissionAction.CREATE, OrderSide.BUY, False),
        (SubmissionAction.CLOSE, OrderSide.SELL, True),
    ],
)
async def test_signed_zero_ordinary_or_partial_size_is_rejected_before_transport(
    action: SubmissionAction,
    side: OrderSide,
    reduce_only: bool,
) -> None:
    identity = order_identity(action=action, side=side)
    signed_zero = Decimal("-0")
    assert signed_zero.is_zero()
    assert signed_zero.is_signed()
    order = FuturesOrder(
        contract="BTC_USDT",
        size=signed_zero,
        price=Decimal("64000"),
        text=identity.client_text,
        reduce_only=reduce_only,
    )
    gate, transport = client([GateHttpResponse(status_code=201, payload={"id_string": "99887766"})])

    with pytest.raises(GateContractError, match="noncanonical_zero"):
        await gate.create_futures_order(
            order,
            identity=identity,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )
    assert transport.requests == []


@pytest.mark.contract
async def test_unsigned_zero_market_price_keeps_canonical_wire_body() -> None:
    identity = order_identity(action=SubmissionAction.CREATE, side=OrderSide.BUY, price=None)
    order = FuturesOrder(
        contract="BTC_USDT",
        size=Decimal("2"),
        price=Decimal("0"),
        text=identity.client_text,
        tif="ioc",
    )
    gate, transport = client([GateHttpResponse(status_code=201, payload={"id_string": "99887766"})])

    result = await gate.create_futures_order(
        order,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state is FuturesOrderReconciliationState.SUBMITTED
    assert b'"price":"0"' in transport.requests[0].body


@pytest.mark.contract
@pytest.mark.parametrize(
    (
        "action",
        "side",
        "identity_price",
        "identity_quantity",
        "wire_size",
        "wire_price",
        "reduce_only",
        "close",
    ),
    [
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.SELL,
            "64000",
            "2",
            "1",
            "65000",
            False,
            False,
            id="reported-combined-close-mismatch",
        ),
        pytest.param(
            SubmissionAction.CREATE,
            OrderSide.SELL,
            "64000",
            "2",
            "2",
            "64000",
            False,
            False,
            id="create-side-sign",
        ),
        pytest.param(
            SubmissionAction.CREATE,
            OrderSide.BUY,
            "64000",
            "2",
            "2",
            "65000",
            False,
            False,
            id="create-price",
        ),
        pytest.param(
            SubmissionAction.CREATE,
            OrderSide.BUY,
            "64000",
            "2",
            "1",
            "64000",
            False,
            False,
            id="create-quantity",
        ),
        pytest.param(
            SubmissionAction.CREATE,
            OrderSide.BUY,
            "64000",
            "2",
            "2",
            "64000",
            True,
            False,
            id="create-reduce-only",
        ),
        pytest.param(
            SubmissionAction.CREATE,
            OrderSide.BUY,
            "64000",
            "2",
            "0",
            "64000",
            True,
            True,
            id="create-close",
        ),
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.SELL,
            "64000",
            "2",
            "-2",
            "64000",
            False,
            False,
            id="close-reduce-only",
        ),
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.SELL,
            "64000",
            "2",
            "2",
            "64000",
            True,
            False,
            id="close-side-sign",
        ),
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.SELL,
            "64000",
            "2",
            "-2",
            "65000",
            True,
            False,
            id="close-price",
        ),
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.SELL,
            "64000",
            "2",
            "-1",
            "64000",
            True,
            False,
            id="close-quantity",
        ),
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.SELL,
            "64000",
            "2",
            "0",
            "64000",
            True,
            True,
            id="direct-full-close-requires-reduce-only-dto",
        ),
        pytest.param(
            SubmissionAction.AMEND,
            OrderSide.BUY,
            "64000",
            "2",
            "2",
            "64000",
            False,
            False,
            id="amend-action",
        ),
        pytest.param(
            SubmissionAction.CANCEL,
            OrderSide.BUY,
            "64000",
            "2",
            "2",
            "64000",
            False,
            False,
            id="cancel-action",
        ),
    ],
)
async def test_futures_order_semantics_must_match_identity_before_transport(
    action: SubmissionAction,
    side: OrderSide,
    identity_price: str,
    identity_quantity: str,
    wire_size: str,
    wire_price: str,
    reduce_only: bool,
    close: bool,
) -> None:
    identity = order_identity(
        action=action,
        side=side,
        price=identity_price,
        quantity=identity_quantity,
    )
    order = FuturesOrder(
        contract="BTC_USDT",
        size=Decimal(wire_size),
        price=Decimal(wire_price),
        text=identity.client_text,
        reduce_only=reduce_only,
        close=close,
    )
    gate, transport = client([GateHttpResponse(status_code=201, payload={"id_string": "99887766"})])

    with pytest.raises(GateContractError, match="logical_order_identity_mismatch"):
        await gate.create_futures_order(
            order,
            identity=identity,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )
    assert transport.requests == []


@pytest.mark.contract
async def test_ordinary_order_unhashable_tif_is_a_stable_contract_error() -> None:
    identity = order_identity()
    order = replace(futures_order(identity), tif={})  # type: ignore[arg-type]
    gate, transport = client([])

    with pytest.raises(GateContractError, match="valid_futures_order_required"):
        await gate.create_futures_order(
            order,
            identity=identity,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )
    assert transport.requests == []


@pytest.mark.contract
def test_malformed_futures_order_payload_is_a_stable_contract_error() -> None:
    identity = order_identity()
    order = replace(futures_order(identity), size={})  # type: ignore[arg-type]
    with pytest.raises(GateContractError, match="valid_futures_order_payload_required"):
        _ = order.payload
