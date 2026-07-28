"""Gate ordinary TARGET exact-cancel and read-recovery contracts."""

from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import OrderLegType, OrderSide, SubmissionAction
from money_pipe.exchange.gate.client import GateRestClient
from money_pipe.exchange.gate.models import (
    FuturesOrder,
    GateHttpRequest,
    GateHttpResponse,
    GateTransport,
    SpotOrder,
)
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.execution.gate_result import GateSubmissionOutcome, VenueOrderState
from money_pipe.execution.identity import (
    LogicalSubmission,
    LogicalSubmissionIdentity,
    LogicalSubmissionRegistry,
)

NOW = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
EXPIRY_MS = int(NOW.timestamp() * 1_000) + 30_000
ORDER_CAPABILITY = _mint_order_authority()


class CancelTransport(GateTransport):
    def __init__(self, outcomes: Iterable[GateHttpResponse | Exception]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[GateHttpRequest] = []

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def client(
    outcomes: Iterable[GateHttpResponse | Exception],
) -> tuple[GateRestClient, CancelTransport]:
    transport = CancelTransport(outcomes)
    return (
        GateRestClient(
            api_key="test-key",
            api_secret=b"test-secret",
            transport=transport,
            clock=lambda: NOW,
        ),
        transport,
    )


def target_identity() -> LogicalSubmissionIdentity:
    return LogicalSubmissionRegistry().register(
        LogicalSubmission(
            environment=Environment.TESTNET,
            hashed_subaccount="sha256:" + "a" * 64,
            intent_id="018f1e2d-3c4b-7a69-8f01-23456789abcd",
            leg_type=OrderLegType.TARGET,
            leg_index=1,
            protection_generation=1,
            exit_attempt_sequence=None,
            action=SubmissionAction.CLOSE,
            side=OrderSide.SELL,
            quantized_price=Decimal("65000.1"),
            quantized_quantity=Decimal("0.1234"),
        )
    )


def target_spot_order() -> SpotOrder:
    amount = Decimal("0.1234")
    price = Decimal("65000.1")
    gross = amount * price
    return SpotOrder(
        symbol="BTC_USDT",
        side=OrderSide.SELL.value,
        amount=amount,
        price=price,
        gross_quote=gross,
        fee_quote=Decimal(0),
        all_in_quote=gross,
    )


def spot_order_payload(
    identity: LogicalSubmissionIdentity,
    *,
    status: str,
    finish_as: str,
    left: str,
    filled_total: str,
) -> dict[str, object]:
    return {
        "id": "99887766",
        "text": identity.client_text,
        "create_time": NOW.timestamp() - 3600,
        "currency_pair": "BTC_USDT",
        "type": "limit",
        "account": "spot",
        "side": "sell",
        "amount": "0.1234",
        "price": "65000.1",
        "time_in_force": "gtc",
        "status": status,
        "finish_as": finish_as,
        "left": left,
        "filled_total": filled_total,
        "rebated_fee": "0",
        "rebated_fee_currency": "USDT",
    }


def spot_fill_payload() -> dict[str, object]:
    return {
        "id": "7001",
        "order_id": "99887766",
        "currency_pair": "BTC_USDT",
        "create_time": NOW.timestamp() - 3599,
        "side": "sell",
        "role": "maker",
        "amount": "0.1234",
        "price": "65000.1",
        "deal": "8021.01234",
        "fee": "0.0001234",
        "fee_currency": "BTC",
        "point_fee": "0",
        "gt_fee": "0",
    }


def target_futures_order(identity: LogicalSubmissionIdentity) -> FuturesOrder:
    return FuturesOrder(
        contract="BTC_USDT",
        size=Decimal("-0.1234"),
        price=Decimal("65000.1"),
        text=identity.client_text,
        tif="gtc",
        reduce_only=True,
        close=False,
    )


def futures_order_payload(
    identity: LogicalSubmissionIdentity,
    *,
    finish_as: str,
    left: str,
) -> dict[str, object]:
    return {
        "id_string": "99887766",
        "contract": "BTC_USDT",
        "create_time": NOW.timestamp() - 3600,
        "status": "finished",
        "finish_as": finish_as,
        "size": "-0.1234",
        "left": left,
        "price": "65000.1",
        "text": identity.client_text,
        "tif": "gtc",
        "is_reduce_only": True,
        "is_close": False,
    }


def futures_fill_payload() -> dict[str, object]:
    return {
        "id": "7001",
        "order_id": "99887766",
        "contract": "BTC_USDT",
        "create_time": NOW.timestamp() - 3599,
        "size": "-0.1234",
        "price": "65000.1",
        "fee": "0.01",
        "close_size": "0.1234",
        "role": "maker",
        "point_fee": "0",
    }


@pytest.mark.contract
async def test_spot_target_cancel_uses_delete_payload_as_authoritative_terminal() -> None:
    identity = target_identity()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=spot_order_payload(
                    identity,
                    status="cancelled",
                    finish_as="cancelled",
                    left="0.1234",
                    filled_total="0",
                ),
            ),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.cancel_spot_order(
        target_spot_order(),
        identity=identity,
        gate_order_id="99887766",
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.order_id == "99887766"
    assert result.state.value == "FAILED"
    assert result.finish_as == "cancelled"
    assert result.snapshot is not None
    assert result.snapshot.venue_state is VenueOrderState.CANCELLED
    assert result.snapshot.cumulative_venue_fill == 0
    assert [(request.method, request.path, request.query) for request in transport.requests] == [
        (
            "DELETE",
            "/spot/orders/99887766",
            "currency_pair=BTC_USDT&account=spot",
        ),
        (
            "GET",
            "/spot/my_trades",
            "currency_pair=BTC_USDT&order_id=99887766&page=1&limit=100&account=spot",
        ),
    ]


@pytest.mark.contract
async def test_spot_target_cancel_unknown_reads_same_id_and_preserves_terminal_fill() -> None:
    identity = target_identity()
    gate, transport = client(
        [
            TimeoutError("private transport detail"),
            GateHttpResponse(
                status_code=200,
                payload=spot_order_payload(
                    identity,
                    status="closed",
                    finish_as="filled",
                    left="0",
                    filled_total="8021.01234",
                ),
            ),
            GateHttpResponse(
                status_code=200,
                payload=[spot_fill_payload()],
            ),
        ]
    )

    result = await gate.cancel_spot_order(
        target_spot_order(),
        identity=identity,
        gate_order_id="99887766",
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.order_id == "99887766"
    assert result.state.value == "RECONCILED"
    assert result.finish_as == "filled"
    assert result.snapshot is not None
    assert result.snapshot.venue_state is VenueOrderState.FILLED
    assert result.snapshot.cumulative_venue_fill == Decimal("0.1234")
    assert [request.method for request in transport.requests] == [
        "DELETE",
        "GET",
        "GET",
    ]
    assert [(request.path, request.query) for request in transport.requests] == [
        (
            "/spot/orders/99887766",
            "currency_pair=BTC_USDT&account=spot",
        ),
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
async def test_spot_target_restart_reconcile_uses_exact_id_not_creation_window() -> None:
    identity = target_identity()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=spot_order_payload(
                    identity,
                    status="cancelled",
                    finish_as="cancelled",
                    left="0.1234",
                    filled_total="0",
                ),
            ),
            GateHttpResponse(status_code=200, payload=[]),
        ]
    )

    result = await gate.reconcile_spot_order(
        target_spot_order(),
        identity=identity,
        sent_at=NOW,
        request_expiry_ms=EXPIRY_MS,
        gate_order_id="99887766",
    )

    assert result.order_id == "99887766"
    assert result.state.value == "FAILED"
    assert result.finish_as == "cancelled"
    assert result.snapshot is not None
    assert result.snapshot.venue_state is VenueOrderState.CANCELLED
    assert [request.path for request in transport.requests] == [
        "/spot/orders/99887766",
        "/spot/my_trades",
    ]


@pytest.mark.contract
async def test_futures_target_cancel_uses_exact_delete_and_terminal_payload() -> None:
    identity = target_identity()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=futures_order_payload(
                    identity,
                    finish_as="cancelled",
                    left="-0.1234",
                ),
            ),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload={"contract": "BTC_USDT", "size": "0.1234"},
            ),
        ]
    )

    result = await gate.cancel_futures_order(
        target_futures_order(identity),
        identity=identity,
        gate_order_id="99887766",
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.order_id == "99887766"
    assert result.state.value == "FAILED"
    assert result.finish_as == "cancelled"
    assert result.snapshot is not None
    assert result.snapshot.venue_state is VenueOrderState.CANCELLED
    assert [(request.method, request.path, request.query) for request in transport.requests] == [
        ("DELETE", "/futures/usdt/orders/99887766", ""),
        (
            "GET",
            "/futures/usdt/my_trades",
            "contract=BTC_USDT&order=99887766&limit=100&offset=0",
        ),
        ("GET", "/futures/usdt/positions/BTC_USDT", ""),
    ]


@pytest.mark.contract
async def test_futures_target_cancel_unknown_reads_same_id_and_terminal_fill() -> None:
    identity = target_identity()
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=200,
                payload=futures_order_payload(
                    identity,
                    finish_as="filled",
                    left="0",
                ),
            ),
            GateHttpResponse(
                status_code=200,
                payload=[futures_fill_payload()],
            ),
            GateHttpResponse(
                status_code=200,
                payload={"contract": "BTC_USDT", "size": "0"},
            ),
        ]
    )

    result = await gate.cancel_futures_order(
        target_futures_order(identity),
        identity=identity,
        gate_order_id="99887766",
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.order_id == "99887766"
    assert result.state.value == "RECONCILED"
    assert result.fill_ids == ("7001",)
    assert result.snapshot is not None
    assert result.snapshot.venue_state is VenueOrderState.FILLED
    assert [request.method for request in transport.requests] == [
        "DELETE",
        "GET",
        "GET",
        "GET",
    ]
    assert [(request.path, request.query) for request in transport.requests] == [
        ("/futures/usdt/orders/99887766", ""),
        ("/futures/usdt/orders/99887766", ""),
        (
            "/futures/usdt/my_trades",
            "contract=BTC_USDT&order=99887766&limit=100&offset=0",
        ),
        ("/futures/usdt/positions/BTC_USDT", ""),
    ]


@pytest.mark.contract
async def test_futures_zero_fill_unknown_not_found_is_not_assumed_cancelled() -> None:
    identity = target_identity()
    gate, transport = client(
        [
            TimeoutError(),
            GateHttpResponse(
                status_code=404,
                payload={"label": "ORDER_NOT_FOUND"},
            ),
        ]
    )

    result = await gate.cancel_futures_order(
        target_futures_order(identity),
        identity=identity,
        gate_order_id="99887766",
        capability=ORDER_CAPABILITY,
        request_expiry_ms=EXPIRY_MS,
    )

    assert result.state.value == "AMBIGUOUS"
    assert result.outcome is GateSubmissionOutcome.READ_UNAVAILABLE
    assert result.snapshot is None
    assert result.error_label == "ORDER_NOT_FOUND"
    assert [request.method for request in transport.requests] == ["DELETE", "GET"]
    assert all(
        request.path == "/futures/usdt/orders/99887766"
        for request in transport.requests
    )


@pytest.mark.contract
async def test_futures_target_restart_reconcile_uses_exact_id_not_creation_window() -> None:
    identity = target_identity()
    gate, transport = client(
        [
            GateHttpResponse(
                status_code=200,
                payload=futures_order_payload(
                    identity,
                    finish_as="cancelled",
                    left="-0.1234",
                ),
            ),
            GateHttpResponse(status_code=200, payload=[]),
            GateHttpResponse(
                status_code=200,
                payload={"contract": "BTC_USDT", "size": "0.1234"},
            ),
        ]
    )

    result = await gate.reconcile_futures_order(
        target_futures_order(identity),
        identity=identity,
        sent_at=NOW,
        request_expiry_ms=EXPIRY_MS,
        gate_order_id="99887766",
    )

    assert result.order_id == "99887766"
    assert result.state.value == "FAILED"
    assert result.finish_as == "cancelled"
    assert result.snapshot is not None
    assert result.snapshot.venue_state is VenueOrderState.CANCELLED
    assert [request.path for request in transport.requests] == [
        "/futures/usdt/orders/99887766",
        "/futures/usdt/my_trades",
        "/futures/usdt/positions/BTC_USDT",
    ]
