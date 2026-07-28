"""Gate REST signing, redaction, and concrete HTTP transport contracts."""

from datetime import UTC, datetime
from typing import Any, cast

import httpx
import pytest
import respx

from money_pipe.exchange.gate.client import GateRestClient
from money_pipe.exchange.gate.models import (
    GateContractError,
    GateHttpRequest,
    GateHttpResponse,
    GateTransport,
    HttpxGateTransport,
)
from money_pipe.exchange.gate.signing import GateSigningError, sign_request
from money_pipe.execution.authority import OrderAuthorityError, _mint_order_authority

TIMESTAMP_SECONDS = 1_784_246_400
EXPIRY_MILLISECONDS = TIMESTAMP_SECONDS * 1_000 + 30_000
BODY = b'{"contract":"BTC_USDT","size":"-1","price":"65000.10"}'
ORDER_CAPABILITY = _mint_order_authority()


class RecordingTransport(GateTransport):
    def __init__(self) -> None:
        self.requests: list[GateHttpRequest] = []

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        self.requests.append(request)
        return GateHttpResponse(status_code=200, payload={"id_string": "12345"})


@pytest.mark.contract
async def test_public_client_request_cannot_select_a_write_method() -> None:
    transport = RecordingTransport()
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: datetime.fromtimestamp(TIMESTAMP_SECONDS, tz=UTC),
    )

    with pytest.raises(TypeError):
        await cast(Any, client.request)("POST", "/futures/usdt/orders", body=BODY)
    assert transport.requests == []


@pytest.mark.contract
async def test_private_signed_write_requires_keyword_only_capability() -> None:
    transport = RecordingTransport()
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: datetime.fromtimestamp(TIMESTAMP_SECONDS, tz=UTC),
    )

    with pytest.raises(TypeError):
        await cast(Any, client)._request(
            "POST",
            "/futures/usdt/orders",
            body=BODY,
        )
    assert transport.requests == []


@pytest.mark.contract
async def test_low_level_send_at_rejects_direct_write_without_capability() -> None:
    transport = RecordingTransport()
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: datetime.fromtimestamp(TIMESTAMP_SECONDS, tz=UTC),
    )

    with pytest.raises(OrderAuthorityError, match="order_authority_required"):
        await cast(Any, client)._send_at(
            "POST",
            "/futures/usdt/orders",
            query="",
            body=BODY,
            request_expiry_ms=EXPIRY_MILLISECONDS,
            now=datetime.fromtimestamp(TIMESTAMP_SECONDS, tz=UTC),
        )

    assert transport.requests == []


def signed_http_request() -> GateHttpRequest:
    return GateHttpRequest(
        method="POST",
        url="https://api-testnet.gateapi.io/api/v4/futures/usdt/orders",
        path="/futures/usdt/orders",
        query="",
        headers={
            "KEY": "test-key",
            "SIGN": "test-signature",
            "Timestamp": str(TIMESTAMP_SECONDS),
            "Content-Type": "application/json",
        },
        body=BODY,
    )


def sign_with(**overrides: Any) -> object:
    values: dict[str, Any] = {
        "api_key": "test-key",
        "api_secret": b"test-secret",
        "method": "POST",
        "path": "/api/v4/futures/usdt/orders",
        "query": "",
        "body": BODY,
        "timestamp_seconds": TIMESTAMP_SECONDS,
        "request_expiry_ms": EXPIRY_MILLISECONDS,
    }
    values.update(overrides)
    return sign_request(**values)


@pytest.mark.contract
def test_signature_keeps_timestamp_seconds_but_expiry_is_unix_milliseconds() -> None:
    signed = sign_request(
        api_key="test-key",
        api_secret=b"test-secret",
        method="POST",
        path="/api/v4/futures/usdt/orders",
        query="",
        body=BODY,
        timestamp_seconds=TIMESTAMP_SECONDS,
        request_expiry_ms=EXPIRY_MILLISECONDS,
    )

    assert signed.body is BODY
    assert signed.headers["Timestamp"] == str(TIMESTAMP_SECONDS)
    assert signed.headers["X-Gate-Exptime"] == str(EXPIRY_MILLISECONDS)
    assert signed.headers["SIGN"] == (
        "7cd763c6b15dce40531dae21462b63915369e744e53ac4ed097c0c5cc1994271f"
        "57fe73ed69ca5e17fdfc12eb3745049024633dd9052b34291f5dae43d9484df"
    )


@pytest.mark.contract
def test_seconds_mistaken_for_expiry_milliseconds_are_rejected() -> None:
    with pytest.raises(GateSigningError, match="future_request_expiry_ms_required"):
        sign_request(
            api_key="test-key",
            api_secret=b"test-secret",
            method="POST",
            path="/api/v4/futures/usdt/orders",
            query="",
            body=BODY,
            timestamp_seconds=TIMESTAMP_SECONDS,
            request_expiry_ms=TIMESTAMP_SECONDS + 30,
        )


@pytest.mark.contract
async def test_client_default_expiry_is_thirty_seconds_in_unix_milliseconds() -> None:
    transport = RecordingTransport()
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: datetime.fromtimestamp(TIMESTAMP_SECONDS + 0.123, tz=UTC),
    )

    await client._request(
        "POST",
        "/futures/usdt/orders",
        capability=ORDER_CAPABILITY,
        body=BODY,
    )

    request = transport.requests[0]
    assert request.body is BODY
    assert request.headers["Timestamp"] == str(TIMESTAMP_SECONDS)
    assert request.headers["X-Gate-Exptime"] == str(EXPIRY_MILLISECONDS + 123)


@pytest.mark.contract
async def test_client_rejects_expiry_already_past_within_current_second() -> None:
    transport = RecordingTransport()
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: datetime.fromtimestamp(TIMESTAMP_SECONDS + 0.123, tz=UTC),
    )

    with pytest.raises(GateSigningError, match="future_request_expiry_ms_required"):
        await client._request(
            "POST",
            "/futures/usdt/orders",
            capability=ORDER_CAPABILITY,
            body=BODY,
            request_expiry_ms=TIMESTAMP_SECONDS * 1_000 + 100,
        )
    assert transport.requests == []


@pytest.mark.contract
async def test_client_rejects_malformed_expiry_with_stable_error() -> None:
    transport = RecordingTransport()
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: datetime.fromtimestamp(TIMESTAMP_SECONDS, tz=UTC),
    )

    with pytest.raises(GateContractError, match="future_request_expiry_ms_required"):
        await client._request(
            "POST",
            "/futures/usdt/orders",
            capability=ORDER_CAPABILITY,
            body=BODY,
            request_expiry_ms={},  # type: ignore[arg-type]
        )
    assert transport.requests == []


@pytest.mark.contract
async def test_httpx_transport_preserves_signed_url_query_and_exact_body_content() -> None:
    url = "https://api-testnet.gateapi.io/api/v4/futures/usdt/orders?status=open"
    request = GateHttpRequest(
        method="POST",
        url=url,
        path="/futures/usdt/orders",
        query="status=open",
        headers={
            "KEY": "test-key",
            "SIGN": "test-signature",
            "Timestamp": str(TIMESTAMP_SECONDS),
            "Content-Type": "application/json",
        },
        body=BODY,
    )
    with respx.mock(assert_all_called=True) as router:
        route = router.post(url).mock(return_value=httpx.Response(201, json={"id_string": "12345"}))
        async with httpx.AsyncClient() as http_client:
            response = await HttpxGateTransport(http_client).send(request)

    sent = route.calls.last.request
    assert str(sent.url) == url
    assert sent.content == BODY
    assert sent.headers["KEY"] == "test-key"
    assert response.status_code == 201
    assert response.payload == {"id_string": "12345"}


@pytest.mark.contract
@pytest.mark.parametrize(
    ("transport_error", "expected_error"),
    [
        (httpx.ReadTimeout("timeout"), TimeoutError),
        (httpx.ConnectError("connection"), ConnectionError),
    ],
)
async def test_httpx_transport_maps_network_failures_to_ambiguous_exceptions(
    transport_error: httpx.RequestError,
    expected_error: type[Exception],
) -> None:
    request = signed_http_request()
    with respx.mock(assert_all_called=True) as router:
        router.post(request.url).mock(side_effect=transport_error)
        async with httpx.AsyncClient() as http_client:
            with pytest.raises(expected_error):
                await HttpxGateTransport(http_client).send(request)


@pytest.mark.contract
@pytest.mark.parametrize("content", [b"", b"not-json"])
async def test_httpx_transport_handles_empty_or_non_json_response_without_echo(
    content: bytes,
) -> None:
    request = signed_http_request()
    with respx.mock(assert_all_called=True) as router:
        router.post(request.url).mock(return_value=httpx.Response(502, content=content))
        async with httpx.AsyncClient() as http_client:
            response = await HttpxGateTransport(http_client).send(request)
    assert response == GateHttpResponse(status_code=502, payload=None)


@pytest.mark.contract
async def test_httpx_transport_maps_invalid_utf8_to_stable_contract_error() -> None:
    request = signed_http_request()
    with respx.mock(assert_all_called=True) as router:
        router.post(request.url).mock(
            return_value=httpx.Response(
                200,
                content=b"\xff",
                headers={"content-type": "application/json"},
            )
        )
        async with httpx.AsyncClient() as http_client:
            with pytest.raises(GateContractError, match="gate_response_utf8_invalid"):
                await HttpxGateTransport(http_client).send(request)


@pytest.mark.contract
async def test_httpx_transport_rejects_malformed_request_dto_before_httpx() -> None:
    async with httpx.AsyncClient() as http_client:
        with pytest.raises(GateContractError, match="valid_gate_http_request_required"):
            await HttpxGateTransport(http_client).send({})  # type: ignore[arg-type]


@pytest.mark.contract
def test_unhashable_signing_input_never_leaks_type_error() -> None:
    with pytest.raises(GateContractError, match="canonical_http_method_required"):
        sign_with(method={})


@pytest.mark.contract
def test_signed_request_and_http_request_repr_redact_key_and_signature() -> None:
    signed = sign_request(
        api_key="repr-secret-key",
        api_secret=b"test-secret",
        method="POST",
        path="/api/v4/futures/usdt/orders",
        query="",
        body=BODY,
        timestamp_seconds=TIMESTAMP_SECONDS,
        request_expiry_ms=EXPIRY_MILLISECONDS,
    )
    request = GateHttpRequest(
        method="POST",
        url="https://api-testnet.gateapi.io/api/v4/futures/usdt/orders",
        path="/futures/usdt/orders",
        query="",
        headers=signed.headers,
        body=BODY,
    )

    for representation in (repr(signed), repr(request)):
        assert "repr-secret-key" not in representation
        assert signed.headers["SIGN"] not in representation


@pytest.mark.contract
@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.gateio.ws/api/v4",
        "https://api-testnet.gateapi.io/api/v4/",
        "https://api-testnet.gateapi.io/api/v4?redirect=live",
        "http://api-testnet.gateapi.io/api/v4",
    ],
)
def test_rest_client_rejects_every_noncanonical_testnet_host(base_url: str) -> None:
    with pytest.raises(GateSigningError, match="testnet_host_required"):
        GateRestClient(
            api_key="test-key",
            api_secret=b"test-secret",
            transport=RecordingTransport(),
            clock=lambda: datetime.fromtimestamp(TIMESTAMP_SECONDS, tz=UTC),
            base_url=base_url,
        )


@pytest.mark.contract
def test_signing_errors_never_echo_key_or_secret() -> None:
    secret = b"do-not-print-this-secret"
    with pytest.raises(GateSigningError) as captured:
        sign_request(
            api_key="do-not-print-this-key",
            api_secret=secret,
            method="POST",
            path="/futures/usdt/orders",
            query="",
            body=BODY,
            timestamp_seconds=TIMESTAMP_SECONDS,
            request_expiry_ms=EXPIRY_MILLISECONDS,
        )

    message = str(captured.value)
    assert "do-not-print-this-key" not in message
    assert secret.decode() not in message


@pytest.mark.contract
@pytest.mark.parametrize(
    ("overrides", "error_code"),
    [
        ({"api_key": ""}, "api_key_required"),
        ({"api_secret": b""}, "api_secret_bytes_required"),
        ({"method": "post"}, "canonical_http_method_required"),
        ({"path": "/futures/usdt/orders"}, "api_v4_path_required"),
        ({"query": "?status=open"}, "original_query_required"),
        ({"body": "{}"}, "exact_body_bytes_required"),
        ({"timestamp_seconds": 0}, "positive_timestamp_seconds_required"),
    ],
)
def test_signing_boundary_rejects_noncanonical_inputs(
    overrides: dict[str, object],
    error_code: str,
) -> None:
    with pytest.raises(GateSigningError, match=error_code):
        sign_with(**overrides)


@pytest.mark.contract
async def test_client_rejects_nonrelative_path_before_transport() -> None:
    transport = RecordingTransport()
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: datetime.fromtimestamp(TIMESTAMP_SECONDS, tz=UTC),
    )

    with pytest.raises(GateSigningError, match="relative_gate_path_required"):
        await client.request("futures/usdt/orders")
    assert transport.requests == []
