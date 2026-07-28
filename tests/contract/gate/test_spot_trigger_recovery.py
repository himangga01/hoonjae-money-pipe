"""Gate spot price-trigger parent/child recovery contracts."""

from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import OrderLegType, OrderSide, SubmissionAction
from money_pipe.exchange.gate.client import GateRestClient
from money_pipe.exchange.gate.models import (
    GateHttpRequest,
    GateHttpResponse,
    GateTransport,
    SpotTriggerRequest,
)
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.execution.identity import (
    LogicalSubmission,
    LogicalSubmissionIdentity,
    LogicalSubmissionRegistry,
)

NOW = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
EXPIRY_MS = int(NOW.timestamp() * 1_000) + 30_000
ORDER_CAPABILITY = _mint_order_authority()


class SpotTriggerTransport(GateTransport):
    def __init__(self, outcomes: Iterable[GateHttpResponse | Exception]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[GateHttpRequest] = []

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def identity() -> LogicalSubmissionIdentity:
    return LogicalSubmissionRegistry().register(
        LogicalSubmission(
            environment=Environment.TESTNET,
            hashed_subaccount="sha256:" + "a" * 64,
            intent_id="018f1e2d-3c4b-7a69-8f01-23456789abcd",
            leg_type=OrderLegType.STOP,
            leg_index=2,
            protection_generation=1,
            exit_attempt_sequence=1,
            action=SubmissionAction.CLOSE,
            side=OrderSide.SELL,
            quantized_price=Decimal("64000.1"),
            quantized_quantity=Decimal("0.1234"),
        )
    )


def trigger_request() -> SpotTriggerRequest:
    return SpotTriggerRequest.long_stop(
        market="BTC_USDT",
        amount=Decimal("0.1234"),
        trigger_price=Decimal("64000.1"),
        expiration_seconds=86_400,
    )


def parent_payload(
    request: SpotTriggerRequest,
    parent_id: str,
    *,
    status: str = "open",
    fired_order_id: object = 0,
    ctime: object | None = None,
    reason: object = "",
) -> dict[str, object]:
    return {
        **request.payload,
        "id": int(parent_id),
        "id_string": parent_id,
        "ctime": int(NOW.timestamp()) if ctime is None else ctime,
        "ftime": 0,
        "fired_order_id": fired_order_id,
        "status": status,
        "reason": reason,
    }


def child_order_payload(
    child_id: str,
    *,
    status: str = "closed",
    finish_as: str = "filled",
    left: str = "0",
    filled_total: str = "7897.6766314",
) -> dict[str, object]:
    return {
        "id": child_id,
        "text": "api",
        "create_time": NOW.timestamp() + 0.25,
        "currency_pair": "BTC_USDT",
        "type": "market",
        "account": "spot",
        "side": "sell",
        "amount": "0.1234",
        "price": "0",
        "time_in_force": "ioc",
        "status": status,
        "finish_as": finish_as,
        "left": left,
        "filled_total": filled_total,
        "rebated_fee": "0",
        "rebated_fee_currency": "USDT",
    }


def trade_payload(
    child_id: str,
    *,
    amount: str = "0.1234",
    price: str = "64000.621",
) -> dict[str, object]:
    return {
        "id": "7001",
        "order_id": child_id,
        "currency_pair": "BTC_USDT",
        "create_time": NOW.timestamp() + 0.375,
        "side": "sell",
        "role": "taker",
        "amount": amount,
        "price": price,
        "deal": str(Decimal(amount) * Decimal(price)),
        "fee": "0.0001234",
        "fee_currency": "BTC",
        "point_fee": "0",
        "gt_fee": "0",
    }


def client(
    outcomes: Iterable[GateHttpResponse | Exception],
) -> tuple[GateRestClient, SpotTriggerTransport]:
    transport = SpotTriggerTransport(outcomes)
    return (
        GateRestClient(
            api_key="test-key",
            api_secret=b"test-secret",
            transport=transport,
            clock=lambda: NOW,
        ),
        transport,
    )


@pytest.mark.contract
async def test_spot_stop_posts_one_market_ioc_price_order_and_binds_parent_id() -> None:
    gate, transport = client(
        [GateHttpResponse(status_code=201, payload={"id": 1432329, "id_string": "1432329"})]
    )

    result = await gate.create_spot_trigger(
        trigger_request(),
        identity=identity(),
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "SUBMITTED"
    assert result.parent_id == "1432329"
    assert result.child_order_id is None
    assert len(transport.requests) == 1
    sent = transport.requests[0]
    assert (sent.method, sent.path, sent.query) == ("POST", "/spot/price_orders", "")
    assert sent.body == (
        b'{"trigger":{"price":"64000.1","rule":"<=","expiration":86400},'
        b'"put":{"type":"market","side":"sell","price":"0","amount":"0.1234",'
        b'"account":"normal","time_in_force":"ioc","text":"api",'
        b'"auto_borrow":false,"auto_repay":false},"market":"BTC_USDT"}'
    )
    assert all(request.path != "/spot/orders" for request in transport.requests)


@pytest.mark.contract
async def test_unknown_spot_stop_recovers_one_exact_parent_without_reposting() -> None:
    requested = trigger_request()
    gate, transport = client(
        [
            TimeoutError("private transport detail"),
            GateHttpResponse(
                status_code=200,
                payload=[parent_payload(requested, "1432329")],
            ),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.create_spot_trigger(
        requested,
        identity=identity(),
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "PARENT_OPEN"
    assert result.parent_id == "1432329"
    assert result.child_order_id is None
    assert sum(request.method == "POST" for request in transport.requests) == 1
    assert [(request.path, request.query) for request in transport.requests[1:]] == [
        (
            "/spot/price_orders",
            "status=open&market=BTC_USDT&account=normal&limit=100&offset=0",
        ),
        (
            "/spot/price_orders",
            "status=finished&market=BTC_USDT&account=normal&limit=100&offset=0",
        ),
    ]


@pytest.mark.contract
async def test_finished_parent_resolves_fired_spot_order_and_authoritative_fills() -> None:
    requested = trigger_request()
    parent = parent_payload(
        requested,
        "1432329",
        status="finish",
        fired_order_id="99887766",
    )
    gate, transport = client(
        [
            GateHttpResponse(status_code=200, payload=parent),
            GateHttpResponse(
                status_code=200,
                payload=child_order_payload("99887766"),
            ),
            GateHttpResponse(
                status_code=200,
                payload=[trade_payload("99887766")],
            ),
        ]
    )

    result = await gate.resolve_spot_trigger(
        "1432329",
        requested,
        identity=identity(),
    )

    assert result.state.value == "RECONCILED"
    assert result.parent_id == "1432329"
    assert result.child_order_id == "99887766"
    assert result.child is not None
    assert result.child.order_id == "99887766"
    assert result.child.order_amount == Decimal("0.1234")
    assert result.child.order_left == 0
    assert result.child.filled_base == Decimal("0.1234")
    assert result.child.fill_ids == ("7001",)
    assert result.child.finish_as == "filled"
    assert [(request.path, request.query) for request in transport.requests] == [
        ("/spot/price_orders/1432329", ""),
        (
            "/spot/orders/99887766",
            "currency_pair=BTC_USDT&account=spot",
        ),
        (
            "/spot/my_trades",
            "currency_pair=BTC_USDT&order_id=99887766&page=1&limit=100&account=spot",
        ),
    ]


@pytest.mark.contract
async def test_cancel_spot_stop_deletes_and_confirms_one_exact_parent() -> None:
    requested = trigger_request()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    requested,
                    "1432329",
                    status="cancelled",
                ),
            )
        ]
    )

    result = await gate.cancel_spot_trigger(
        "1432329",
        requested,
        identity=identity(),
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "FAILED"
    assert result.parent_id == "1432329"
    assert result.parent_status == "cancelled"
    assert len(transport.requests) == 1
    assert (
        transport.requests[0].method,
        transport.requests[0].path,
    ) == ("DELETE", "/spot/price_orders/1432329")


@pytest.mark.contract
async def test_public_spot_trigger_reconcile_uses_only_exact_list_reads() -> None:
    requested = trigger_request()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=[parent_payload(requested, "1432329")],
            ),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.reconcile_spot_trigger(
        requested,
        identity=identity(),
        sent_at=NOW,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "PARENT_OPEN"
    assert result.parent_id == "1432329"
    assert transport.requests
    assert all(request.method == "GET" for request in transport.requests)


@pytest.mark.contract
async def test_unknown_spot_stop_with_two_exact_candidates_is_ambiguous() -> None:
    requested = trigger_request()
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=[
                    parent_payload(requested, "1432329"),
                    parent_payload(requested, "1432330"),
                ],
            ),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.create_spot_trigger(
        requested,
        identity=identity(),
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "AMBIGUOUS"
    assert result.parent_id is None
    assert result.replacement_allowed is False
    assert sum(request.method == "POST" for request in transport.requests) == 1


@pytest.mark.contract
@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("finish", "child id was not returned"),
        ("undocumented", "unknown venue reason"),
    ],
)
async def test_unclear_parent_status_or_reason_without_child_is_ambiguous(
    status: str,
    reason: str,
) -> None:
    requested = trigger_request()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    requested,
                    "1432329",
                    status=status,
                    fired_order_id=0,
                    reason=reason,
                ),
            )
        ]
    )

    result = await gate.resolve_spot_trigger(
        "1432329",
        requested,
        identity=identity(),
    )

    assert result.state.value == "AMBIGUOUS"
    assert result.replacement_allowed is False
    assert len(transport.requests) == 1


@pytest.mark.contract
async def test_unknown_cancel_recovers_by_parent_get_without_second_delete() -> None:
    requested = trigger_request()
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=parent_payload(
                    requested,
                    "1432329",
                    status="cancelled",
                ),
            ),
        ]
    )

    result = await gate.cancel_spot_trigger(
        "1432329",
        requested,
        identity=identity(),
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "FAILED"
    assert result.parent_status == "cancelled"
    assert [request.method for request in transport.requests] == ["DELETE", "GET"]
    assert [request.path for request in transport.requests] == [
        "/spot/price_orders/1432329",
        "/spot/price_orders/1432329",
    ]


@pytest.mark.contract
async def test_fired_market_ioc_partial_is_terminal_with_authoritative_left() -> None:
    requested = trigger_request()
    parent = parent_payload(
        requested,
        "1432329",
        status="finish",
        fired_order_id="99887766",
    )
    gate, _ = client(
        [
            GateHttpResponse(status_code=200, payload=parent),
            GateHttpResponse(
                status_code=200,
                payload=child_order_payload(
                    "99887766",
                    status="closed",
                    finish_as="ioc",
                    left="0.0234",
                    filled_total="6400.0621",
                ),
            ),
            GateHttpResponse(
                status_code=200,
                payload=[
                    trade_payload(
                        "99887766",
                        amount="0.1",
                        price="64000.621",
                    )
                ],
            ),
        ]
    )

    result = await gate.resolve_spot_trigger(
        "1432329",
        requested,
        identity=identity(),
    )

    assert result.state.value == "FAILED"
    assert result.child is not None
    assert result.child.state.value == "FAILED"
    assert result.child.finish_as == "ioc"
    assert result.child.filled_base == Decimal("0.1")
    assert result.child.order_left == Decimal("0.0234")
    assert result.child.fill_ids == ("7001",)
