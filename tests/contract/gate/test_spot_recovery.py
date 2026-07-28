"""Gate spot order identity, exact-wire, and unknown-outcome recovery contracts."""

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import OrderLegType, OrderSide, SubmissionAction
from money_pipe.exchange.gate.client import (
    GateApiError,
    GateRestClient,
)
from money_pipe.exchange.gate.models import (
    GateHttpRequest,
    GateHttpResponse,
    GateTransport,
    SpotOrder,
)
from money_pipe.execution.authority import OrderAuthorityError, _mint_order_authority
from money_pipe.execution.identity import (
    LogicalSubmission,
    LogicalSubmissionIdentity,
    LogicalSubmissionRegistry,
)
from money_pipe.execution.gate_result import GateSubmissionOutcome

NOW = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
EXPIRY_MS = int(NOW.timestamp() * 1_000) + 30_000
ORDER_CAPABILITY = _mint_order_authority()


class SpotTransport(GateTransport):
    def __init__(self, outcomes: Iterable[GateHttpResponse | Exception]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[GateHttpRequest] = []

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class CountingClock:
    def __init__(self, *, raises: bool = False) -> None:
        self.calls = 0
        self.raises = raises

    def __call__(self) -> datetime:
        self.calls += 1
        if self.raises:
            raise AssertionError("clock_must_not_be_read")
        return NOW


def identity(
    *,
    environment: Environment = Environment.TESTNET,
    action: SubmissionAction = SubmissionAction.CREATE,
    side: OrderSide = OrderSide.BUY,
    price: str = "65000.1",
    quantity: str = "0.1234",
) -> LogicalSubmissionIdentity:
    return LogicalSubmissionRegistry().register(
        LogicalSubmission(
            environment=environment,
            hashed_subaccount="sha256:" + "a" * 64,
            intent_id="018f1e2d-3c4b-7a69-8f01-23456789abcd",
            leg_type=OrderLegType.ENTRY,
            leg_index=0,
            protection_generation=None,
            exit_attempt_sequence=None,
            action=action,
            side=side,
            quantized_price=Decimal(price),
            quantized_quantity=Decimal(quantity),
        )
    )


def spot_order(*, side: str = "BUY") -> SpotOrder:
    amount = Decimal("0.1234")
    price = Decimal("65000.1")
    gross = amount * price
    fee = gross * Decimal("0.001")
    return SpotOrder(
        symbol="BTC_USDT",
        side=side,
        amount=amount,
        price=price,
        gross_quote=gross,
        fee_quote=fee,
        all_in_quote=gross + fee,
    )


def observed_order(
    logical_identity: LogicalSubmissionIdentity,
    order_id: str,
    *,
    status: str = "closed",
    left: str = "0",
    filled_total: str = "8021.01234",
    rebated_fee: str = "0",
    rebated_fee_currency: str = "USDT",
) -> dict[str, object]:
    return {
        "id": order_id,
        "text": logical_identity.client_text,
        "create_time": NOW.timestamp() + 0.125,
        "currency_pair": "BTC_USDT",
        "type": "limit",
        "account": "spot",
        "side": "buy",
        "amount": "0.1234",
        "price": "65000.1",
        "time_in_force": "gtc",
        "status": status,
        "left": left,
        "filled_total": filled_total,
        "rebated_fee": rebated_fee,
        "rebated_fee_currency": rebated_fee_currency,
    }


def trade(
    order_id: str,
    *,
    trade_id: str = "7001",
    amount: str = "0.1234",
    price: str = "65000.1",
    pair: str = "BTC_USDT",
    side: str = "buy",
    role: str = "taker",
    deal: str | None = None,
    point_fee: str = "0",
    gt_fee: str = "0",
) -> dict[str, object]:
    resolved_deal = (
        str(Decimal(amount) * Decimal(price))
        if deal is None
        else deal
    )
    return {
        "id": trade_id,
        "order_id": order_id,
        "currency_pair": pair,
        "create_time": NOW.timestamp() + 0.25,
        "side": side,
        "role": role,
        "amount": amount,
        "price": price,
        "deal": resolved_deal,
        "fee": "0.0001234",
        "fee_currency": "BTC",
        "point_fee": point_fee,
        "gt_fee": gt_fee,
    }


def client(
    outcomes: Iterable[GateHttpResponse | Exception],
    *,
    clock: CountingClock | None = None,
) -> tuple[GateRestClient, SpotTransport, CountingClock]:
    transport = SpotTransport(outcomes)
    resolved_clock = clock or CountingClock()
    return (
        GateRestClient(
            api_key="test-key",
            api_secret=b"test-secret",
            transport=transport,
            clock=resolved_clock,
        ),
        transport,
        resolved_clock,
    )


@pytest.mark.contract
async def test_spot_order_posts_one_exact_identity_bound_body() -> None:
    logical_identity = identity()
    gate, transport, _ = client([GateHttpResponse(status_code=201, payload={"id": "99887766"})])

    result = await gate.create_spot_order(
        spot_order(),
        identity=logical_identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "SUBMITTED"
    assert result.order_id == "99887766"
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert (request.method, request.path, request.query) == ("POST", "/spot/orders", "")
    assert request.headers["X-Gate-Exptime"] == str(EXPIRY_MS)
    assert request.headers["Timestamp"] == str(int(NOW.timestamp()))
    assert request.headers["SIGN"] == (
        "b03a639708047ac8cd22f1d0d0abdc775a2ee782a4c78f65ce3479f8a3052911"
        "d9728b8f5a796a76333e8f945c4478cdc76b63dac8f9586e99e6f2032f49971d"
    )
    assert request.body == (
        b'{"text":"'
        + logical_identity.client_text.encode("ascii")
        + b'","currency_pair":"BTC_USDT","type":"limit","account":"spot",'
        b'"side":"buy","amount":"0.1234","price":"65000.1",'
        b'"time_in_force":"gtc","auto_borrow":false}'
    )


@pytest.mark.contract
async def test_public_spot_reconcile_reads_persisted_identity_without_post() -> None:
    logical_identity = identity()
    gate, transport, _ = client(
        [
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[observed_order(logical_identity, "99887766")],
            ),
            GateHttpResponse(
                status_code=200,
                payload=[trade("99887766")],
            ),
        ]
    )

    result = await gate.reconcile_spot_order(
        spot_order(),
        identity=logical_identity,
        sent_at=NOW,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "RECONCILED"
    assert result.order_id == "99887766"
    assert transport.requests
    assert all(request.method == "GET" for request in transport.requests)


@pytest.mark.contract
async def test_spot_order_requires_authority_before_clock_or_transport() -> None:
    exploding_clock = CountingClock(raises=True)
    gate, transport, clock = client([], clock=exploding_clock)

    with pytest.raises(OrderAuthorityError, match="order_authority_required"):
        await gate.create_spot_order(
            spot_order(),
            identity=identity(),
            capability=object(),  # type: ignore[arg-type]
            request_expiry_ms=EXPIRY_MS,
        )

    assert clock.calls == 0
    assert transport.requests == []


@pytest.mark.contract
@pytest.mark.parametrize(
    "mismatched_identity",
    [
        identity(environment=Environment.LIVE),
        identity(action=SubmissionAction.CLOSE),
        identity(side=OrderSide.SELL),
        identity(price="65000.2"),
        identity(quantity="0.1233"),
    ],
    ids=["live", "close", "side", "price", "amount"],
)
async def test_spot_order_semantics_must_exactly_match_identity_before_clock(
    mismatched_identity: LogicalSubmissionIdentity,
) -> None:
    clock = CountingClock()
    gate, transport, _ = client([], clock=clock)

    with pytest.raises(GateApiError, match="logical_spot_order_identity_mismatch"):
        await gate.create_spot_order(
            spot_order(),
            identity=mismatched_identity,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )

    assert clock.calls == 0
    assert transport.requests == []


@pytest.mark.contract
@pytest.mark.parametrize(
    "unknown_outcome",
    [
        GateHttpResponse(status_code=408, payload=None),
        GateHttpResponse(status_code=429, payload=None),
        GateHttpResponse(status_code=503, payload=None),
        TimeoutError("private transport text"),
        ConnectionError("private transport text"),
    ],
)
async def test_spot_unknown_outcome_reconciles_finished_order_without_blind_retry(
    unknown_outcome: GateHttpResponse | Exception,
) -> None:
    logical_identity = identity()
    gate, transport, _ = client(
        [
            unknown_outcome,
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[observed_order(logical_identity, "99887766")],
            ),
            GateHttpResponse(
                status_code=200,
                payload=[trade("99887766")],
            ),
        ]
    )

    result = await gate.create_spot_order(
        spot_order(),
        identity=logical_identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "RECONCILED"
    assert result.order_id == "99887766"
    assert result.fill_ids == ("7001",)
    assert result.fills[0].fee == Decimal("0.0001234")
    assert result.fills[0].fee_currency == "BTC"
    assert result.order_amount == Decimal("0.1234")
    assert result.order_left == 0
    assert result.filled_base == Decimal("0.1234")
    assert result.filled_quote == Decimal("8021.01234")
    assert sum(request.method == "POST" for request in transport.requests) == 1
    assert [(request.path, request.query) for request in transport.requests[1:]] == [
        (
            f"/spot/orders/{logical_identity.client_text}",
            "currency_pair=BTC_USDT&account=spot",
        ),
        (
            "/spot/orders",
            "currency_pair=BTC_USDT&status=finished&page=1&limit=100&account=spot",
        ),
        (
            "/spot/my_trades",
            "currency_pair=BTC_USDT&order_id=99887766&page=1&limit=100&account=spot",
        ),
    ]


@pytest.mark.contract
async def test_spot_unknown_post_read_failure_remains_unknown() -> None:
    logical_identity = identity()
    gate, transport, _ = client(
        [
            TimeoutError("private-post-detail"),
            GateHttpResponse(
                status_code=429,
                payload={"label": "TOO_FAST"},
            ),
        ]
    )

    result = await gate.create_spot_order(
        spot_order(),
        identity=logical_identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.outcome is GateSubmissionOutcome.READ_UNAVAILABLE
    assert result.snapshot is None
    assert result.error_label == "TOO_FAST"
    assert [request.method for request in transport.requests] == ["POST", "GET"]
    assert transport.requests[1].path == (
        f"/spot/orders/{logical_identity.client_text}"
    )
    assert transport.requests[1].query == "currency_pair=BTC_USDT&account=spot"


@pytest.mark.contract
async def test_spot_fill_uses_deal_and_preserves_every_fee_currency() -> None:
    logical_identity = identity()
    gate, _, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=observed_order(
                    logical_identity,
                    "99887766",
                    filled_total="8021.01235",
                    rebated_fee="0.05",
                    rebated_fee_currency="BTC",
                ),
            ),
            GateHttpResponse(
                status_code=200,
                payload=[
                    trade(
                        "99887766",
                        deal="8021.01235",
                        role="maker",
                        point_fee="3",
                        gt_fee="0.2",
                    )
                ],
            ),
        ]
    )

    result = await gate.create_spot_order(
        spot_order(),
        identity=logical_identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    fill = result.fills[0]
    assert fill.deal == Decimal("8021.01235")
    assert fill.role == "maker"
    assert fill.point_fee == Decimal("3")
    assert fill.gt_fee == Decimal("0.2")
    assert result.filled_quote == fill.deal
    assert result.rebated_fee == Decimal("0.05")
    assert result.rebated_fee_currency == "BTC"
    assert not hasattr(fill, "rebated_fee")
    assert not hasattr(fill, "rebated_fee_currency")


@pytest.mark.contract
@pytest.mark.parametrize(
    ("status", "expected_state"),
    [("open", "ORDER_OPEN"), ("cancelled", "FAILED")],
)
async def test_spot_partial_fill_is_authoritative_and_never_replaced(
    status: str,
    expected_state: str,
) -> None:
    logical_identity = identity()
    partial = observed_order(
        logical_identity,
        "99887766",
        status=status,
        left="0.0234",
        filled_total="6500.01",
    )
    open_page = [partial] if status == "open" else []
    finished_page = [] if status == "open" else [partial]
    gate, transport, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=open_page),
            GateHttpResponse(status_code=200, payload=finished_page),
            GateHttpResponse(
                status_code=200,
                payload=[trade("99887766", amount="0.1")],
            ),
        ]
    )

    result = await gate.create_spot_order(
        spot_order(),
        identity=logical_identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == expected_state
    assert result.replacement_allowed is False
    assert result.order_left == Decimal("0.0234")
    assert result.filled_base == Decimal("0.1")
    assert sum(request.method == "POST" for request in transport.requests) == 1


@pytest.mark.contract
async def test_spot_unknown_outcome_with_no_identity_match_remains_unknown() -> None:
    gate, transport, _ = client(
        [
            TimeoutError("private timeout details"),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.create_spot_order(
        spot_order(),
        identity=identity(),
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.outcome is GateSubmissionOutcome.SUBMISSION_UNKNOWN
    assert result.snapshot is None
    assert result.error_label is None
    assert sum(request.method == "POST" for request in transport.requests) == 1


@pytest.mark.contract
async def test_spot_multiple_identity_matches_are_ambiguous_without_trade_reads() -> None:
    logical_identity = identity()
    gate, transport, _ = client(
        [
            GateHttpResponse(status_code=503, payload=None),
            GateHttpResponse(
                status_code=200,
                payload=[
                    observed_order(
                        logical_identity,
                        "99887766",
                        status="open",
                        left="0.1234",
                        filled_total="0",
                    )
                ],
            ),
            GateHttpResponse(
                status_code=200,
                payload=[observed_order(logical_identity, "99887767")],
            ),
        ]
    )

    result = await gate.create_spot_order(
        spot_order(),
        identity=logical_identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "AMBIGUOUS"
    assert result.order_id is None
    assert result.replacement_allowed is False
    assert len(transport.requests) == 3


@pytest.mark.contract
@pytest.mark.parametrize(
    ("field", "conflicting_value"),
    [
        ("currency_pair", "ETH_USDT"),
        ("side", "sell"),
        ("amount", "0.1233"),
        ("price", "65000.2"),
    ],
)
async def test_spot_same_identity_with_conflicting_wire_economics_is_ambiguous(
    field: str,
    conflicting_value: str,
) -> None:
    logical_identity = identity()
    conflict = observed_order(logical_identity, "99887766")
    conflict[field] = conflicting_value
    gate, transport, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(status_code=200, payload=[conflict]),
        ]
    )

    result = await gate.create_spot_order(
        spot_order(),
        identity=logical_identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "AMBIGUOUS"
    assert result.replacement_allowed is False
    assert len(transport.requests) == 3


@pytest.mark.contract
@pytest.mark.parametrize(
    "conflicting_trade",
    [
        trade("99887766", amount="0.12"),
        trade("99887766", pair="ETH_USDT"),
        trade("99887766", side="sell"),
        trade("99887766", price="65000.2"),
    ],
    ids=["amount", "pair", "side", "price"],
)
async def test_spot_fill_conflicts_are_ambiguous_and_never_replaced(
    conflicting_trade: dict[str, object],
) -> None:
    logical_identity = identity()
    gate, _, _ = client(
        [
            TimeoutError(),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload=[observed_order(logical_identity, "99887766")],
            ),
            GateHttpResponse(status_code=200, payload=[conflicting_trade]),
        ]
    )

    result = await gate.create_spot_order(
        spot_order(),
        identity=logical_identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "AMBIGUOUS"
    assert result.replacement_allowed is False


@pytest.mark.contract
async def test_spot_order_internal_economics_are_validated_before_transport() -> None:
    malformed = replace(spot_order(), gross_quote=Decimal("1"))
    gate, transport, clock = client([])

    with pytest.raises(GateApiError, match="valid_spot_order_economics_required"):
        await gate.create_spot_order(
            malformed,
            identity=identity(),
            capability=ORDER_CAPABILITY,
            request_expiry_ms=EXPIRY_MS,
        )

    assert clock.calls == 0
    assert transport.requests == []
