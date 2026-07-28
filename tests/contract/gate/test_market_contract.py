"""Gate market metadata, capability, sizing, and close-order contracts."""

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import OrderLegType, OrderSide, PositionDirection, SubmissionAction
from money_pipe.exchange.gate.client import GateRestClient
from money_pipe.exchange.gate.market import (
    GateMarketError,
    build_futures_close_order,
    build_spot_order,
    decimal_size_capability_hash,
    parse_perpetual_readback,
    parse_risk_tiers,
    quantize_contract_size,
    quantize_entry,
    quantize_stop,
    resolve_futures_execution_terms,
    resolve_leverage,
    select_perpetual,
    select_spot,
    validate_ordinary_client_text,
)
from money_pipe.exchange.gate.models import (
    DecimalSizeCapabilityAttestation,
    DecimalSizeCapabilityProvenance,
    FencedPositionSnapshot,
    FuturesOrder,
    FuturesOrderReconciliationState,
    GateContractError,
    GateHttpRequest,
    GateHttpResponse,
    GateTransport,
    PerpetualCapabilityAttestation,
    PerpetualCapabilityEvidence,
    PerpetualCapabilityPort,
)
from money_pipe.execution.authority import _mint_order_authority
from money_pipe.execution.identity import (
    LogicalSubmission,
    LogicalSubmissionIdentity,
    LogicalSubmissionRegistry,
)

NOW = datetime(2026, 7, 17, tzinfo=UTC)
ORDER_CAPABILITY = _mint_order_authority()


class QueueTransport(GateTransport):
    def __init__(self, responses: Iterable[GateHttpResponse]) -> None:
        self.responses = list(responses)
        self.requests: list[GateHttpRequest] = []

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        self.requests.append(request)
        return self.responses.pop(0)


class VerifiedCapabilities(PerpetualCapabilityPort):
    def __init__(self) -> None:
        self.contracts: list[str] = []

    async def attest_perpetual_safety(self, contract: str) -> PerpetualCapabilityAttestation:
        self.contracts.append(contract)
        return PerpetualCapabilityAttestation(
            contract=contract,
            auto_add_margin_off=True,
            evidence=PerpetualCapabilityEvidence.GATE_TESTNET_VERIFIED,
        )


class RejectedCapabilities(PerpetualCapabilityPort):
    def __init__(self, *, raises: bool) -> None:
        self.raises = raises

    async def attest_perpetual_safety(self, contract: str) -> PerpetualCapabilityAttestation:
        if self.raises:
            raise TimeoutError("unavailable")
        return PerpetualCapabilityAttestation(
            contract=f"OTHER_{contract}",
            auto_add_margin_off=False,
            evidence=PerpetualCapabilityEvidence.GATE_TESTNET_VERIFIED,
        )


def contract_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "BTC_USDT",
        "type": "direct",
        "status": "trading",
        "in_delisting": False,
        "quanto_multiplier": "0.0001",
        "order_price_round": "0.1",
        "order_size_min": "1",
        "order_size_max": "100",
        "enable_decimal": False,
        "leverage_min": "1",
        "leverage_max": "20",
    }
    payload.update(overrides)
    return payload


def spot_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "BTC_USDT",
        "base": "BTC",
        "quote": "USDT",
        "min_base_amount": "0.0001",
        "min_quote_amount": "1",
        "max_base_amount": "100",
        "max_quote_amount": "1000000",
        "amount_precision": 4,
        "precision": 1,
        "trade_status": "tradable",
    }
    payload.update(overrides)
    return payload


def decimal_size_attestation(
    *,
    contract: str = "BTC_USDT",
    environment: Environment = Environment.TESTNET,
    hashed_account: str = "sha256:" + "b" * 64,
    observed_at: datetime = NOW - timedelta(seconds=1),
    expires_at: datetime = NOW + timedelta(minutes=5),
    size_quantum: Decimal = Decimal("0.0001"),
    provenance: DecimalSizeCapabilityProvenance = (
        DecimalSizeCapabilityProvenance.GATE_TESTNET_VERIFIED
    ),
    evidence_hash: str | None = None,
) -> DecimalSizeCapabilityAttestation:
    resolved_hash = evidence_hash or decimal_size_capability_hash(
        contract=contract,
        environment=environment,
        hashed_account=hashed_account,
        observed_at=observed_at,
        expires_at=expires_at,
        size_quantum=size_quantum,
        provenance=provenance,
    )
    return DecimalSizeCapabilityAttestation(
        contract=contract,
        environment=environment,
        hashed_account=hashed_account,
        observed_at=observed_at,
        expires_at=expires_at,
        size_quantum=size_quantum,
        provenance=provenance,
        evidence_hash=resolved_hash,
    )


def risk_tiers() -> list[dict[str, object]]:
    return [
        {
            "tier": 1,
            "risk_limit": "20000",
            "leverage_max": "5",
            "maintenance_rate": "0.005",
        },
        {
            "tier": 2,
            "risk_limit": "30000",
            "leverage_max": "4",
            "maintenance_rate": "0.01",
        },
    ]


def position_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "contract": "BTC_USDT",
        "size": "2",
        "lever": "2",
        "leverage_max": "5",
        "risk_limit": "20000",
        "pos_margin_mode": "isolated",
    }
    payload.update(overrides)
    return payload


def client_with_configuration(
    final_position: dict[str, object],
    *,
    capabilities: PerpetualCapabilityPort | None,
    mutation_position: dict[str, object] | None = None,
) -> tuple[GateRestClient, QueueTransport]:
    transport = QueueTransport(
        [
            GateHttpResponse(status_code=200, payload=contract_payload()),
            GateHttpResponse(status_code=200, payload=risk_tiers()),
            GateHttpResponse(status_code=200, payload=position_payload()),
            GateHttpResponse(
                status_code=200,
                payload=mutation_position or position_payload(lever="3"),
            ),
            GateHttpResponse(status_code=200, payload=final_position),
        ]
    )
    return (
        GateRestClient(
            api_key="test-key",
            api_secret=b"test-secret",
            transport=transport,
            clock=lambda: NOW,
            capability_port=capabilities,
        ),
        transport,
    )


def close_identity(
    *,
    quantity: str,
    price: str,
    side: OrderSide,
    action: SubmissionAction = SubmissionAction.CLOSE,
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
            quantized_price=Decimal(price),
            quantized_quantity=Decimal(quantity),
        )
    )


@pytest.mark.contract
def test_market_selectors_require_exact_usdt_products() -> None:
    perpetual = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    spot = select_spot([spot_payload()], "BTC_USDT")
    assert perpetual.name == "BTC_USDT"
    assert spot.symbol == "BTC_USDT"
    assert spot.quote == "USDT"
    assert spot.max_base_amount == 100
    assert spot.max_quote_amount == 1_000_000

    for payload in (
        contract_payload(type="inverse"),
        contract_payload(status="delisting"),
        contract_payload(in_delisting=True),
        contract_payload(name="BTC_USDC"),
    ):
        with pytest.raises(GateMarketError):
            select_perpetual([payload], str(payload["name"]), settle="USDT")
    with pytest.raises(GateMarketError, match="usdt_settle_required"):
        select_perpetual([contract_payload()], "BTC_USDT", settle="BTC")
    with pytest.raises(GateMarketError, match="usdt_quote_required"):
        select_spot(
            [spot_payload(id="BTC_USDC", quote="USDC")],
            "BTC_USDC",
        )


@pytest.mark.contract
def test_spot_order_quantizes_and_enforces_fee_inclusive_usdt_budget() -> None:
    market = select_spot([spot_payload()], "BTC_USDT")
    order = build_spot_order(
        market=market,
        side=OrderSide.BUY,
        amount=Decimal("0.123456"),
        price=Decimal("65000.19"),
        fee_rate=Decimal("0.001"),
        max_usdt_all_in=Decimal("8030"),
    )

    assert order.amount == Decimal("0.1234")
    assert order.price == Decimal("65000.1")
    assert order.gross_quote == order.amount * order.price
    assert order.all_in_quote == order.gross_quote * Decimal("1.001")

    with pytest.raises(GateMarketError, match="usdt_all_in_budget_exceeded"):
        build_spot_order(
            market=market,
            side=OrderSide.BUY,
            amount=Decimal("0.123456"),
            price=Decimal("65000.19"),
            fee_rate=Decimal("0.001"),
            max_usdt_all_in=order.all_in_quote - Decimal("0.0001"),
        )


@pytest.mark.contract
@pytest.mark.parametrize(
    ("amount", "price", "error_code"),
    [
        ("0.00001", "65000", "dust_quantity"),
        ("100.0001", "1", "spot_base_amount_out_of_bounds"),
        ("20", "60000", "spot_quote_amount_out_of_bounds"),
    ],
)
def test_spot_order_enforces_min_max_base_and_quote(
    amount: str,
    price: str,
    error_code: str,
) -> None:
    market = select_spot([spot_payload()], "BTC_USDT")
    with pytest.raises(GateMarketError, match=error_code):
        build_spot_order(
            market=market,
            side=OrderSide.BUY,
            amount=Decimal(amount),
            price=Decimal(price),
            fee_rate=Decimal("0.001"),
            max_usdt_all_in=Decimal("2000000"),
        )


@pytest.mark.contract
def test_market_selectors_reject_ambiguous_missing_and_malformed_metadata() -> None:
    with pytest.raises(GateMarketError, match="ambiguous_spot_metadata"):
        select_spot([spot_payload(), spot_payload()], "BTC_USDT")
    with pytest.raises(GateMarketError, match="exact_spot_not_found"):
        select_spot([spot_payload()], "ETH_USDT")
    with pytest.raises(GateMarketError, match="spot_market_rejected"):
        select_spot([spot_payload(trade_status="untradable")], "BTC_USDT")
    with pytest.raises(GateMarketError, match="nonnegative_integer_metadata_required"):
        select_spot([spot_payload(precision=-1)], "BTC_USDT")
    with pytest.raises(GateMarketError, match="mapping_payload_required"):
        select_spot(["not-a-mapping"], "BTC_USDT")

    with pytest.raises(GateMarketError, match="ambiguous_contract_metadata"):
        select_perpetual(
            [contract_payload(), contract_payload()],
            "BTC_USDT",
            settle="USDT",
        )
    with pytest.raises(GateMarketError, match="exact_contract_not_found"):
        select_perpetual([contract_payload()], "ETH_USDT", settle="USDT")
    with pytest.raises(GateMarketError, match="enable_decimal_required"):
        select_perpetual(
            [contract_payload(enable_decimal="false")],
            "BTC_USDT",
            settle="USDT",
        )
    with pytest.raises(GateMarketError, match="decimal_metadata_required"):
        select_perpetual(
            [contract_payload(quanto_multiplier=0.0001)],
            "BTC_USDT",
            settle="USDT",
        )
    with pytest.raises(GateMarketError, match="positive_decimal_metadata_required"):
        select_perpetual(
            [contract_payload(quanto_multiplier="NaN")],
            "BTC_USDT",
            settle="USDT",
        )


@pytest.mark.contract
def test_risk_tier_and_position_schema_fail_closed() -> None:
    with pytest.raises(GateMarketError, match="risk_tiers_required"):
        parse_risk_tiers([])
    with pytest.raises(GateMarketError, match="positive_risk_tier_required"):
        parse_risk_tiers([{**risk_tiers()[0], "tier": 0}])
    with pytest.raises(GateMarketError, match="ordered_unique_risk_tiers_required"):
        parse_risk_tiers(list(reversed(risk_tiers())))

    tiers = parse_risk_tiers(risk_tiers())
    fallback = position_payload(leverage="2")
    fallback.pop("lever")
    assert parse_perpetual_readback(fallback, tiers).leverage == Decimal("2")
    with pytest.raises(GateMarketError, match="readback_contract_required"):
        parse_perpetual_readback(position_payload(contract=""), tiers)
    with pytest.raises(GateMarketError, match="current_risk_tier_required"):
        parse_perpetual_readback(position_payload(risk_limit="99999"), tiers)


@pytest.mark.contract
@pytest.mark.parametrize(
    ("enable_decimal", "capability", "expected_quantum"),
    [
        (False, None, Decimal("1")),
        (
            True,
            decimal_size_attestation(size_quantum=Decimal("0.0001")),
            Decimal("0.0001"),
        ),
    ],
)
def test_perpetual_execution_terms_bind_authoritative_contract_metadata(
    enable_decimal: bool,
    capability: DecimalSizeCapabilityAttestation | None,
    expected_quantum: Decimal,
) -> None:
    metadata = select_perpetual(
        [
            contract_payload(
                enable_decimal=enable_decimal,
                order_size_min="0.001",
                order_size_max="123.456",
            )
        ],
        "BTC_USDT",
        settle="USDT",
    )

    terms = resolve_futures_execution_terms(
        metadata,
        metadata_hash="sha256:metadata-v1",
        environment=Environment.TESTNET,
        hashed_account="sha256:" + "b" * 64,
        now=NOW,
        size_capability=capability,
    )

    assert terms.symbol == metadata.name
    assert terms.metadata_hash == "sha256:metadata-v1"
    assert terms.quanto_multiplier == Decimal("0.0001")
    assert terms.contract_quantum == expected_quantum
    assert terms.contract_min == Decimal("0.001")
    assert terms.contract_max == Decimal("123.456")
    assert terms.price_tick == Decimal("0.1")


@pytest.mark.contract
def test_order_size_min_is_a_bound_not_a_decimal_quantum() -> None:
    metadata = select_perpetual(
        [contract_payload(enable_decimal=True, order_size_min="0.001")],
        "BTC_USDT",
        settle="USDT",
    )
    with pytest.raises(GateMarketError, match="UNSUPPORTED_SIZE_QUANTUM_CAPABILITY"):
        quantize_contract_size(
            Decimal("1.23456"),
            metadata,
            environment=Environment.TESTNET,
            hashed_account="sha256:" + "b" * 64,
            now=NOW,
            size_capability=None,
            max_base_exposure=Decimal("1"),
            price=Decimal("65000"),
            fee_rate=Decimal("0.001"),
            max_usdt_all_in=Decimal("100000"),
        )

    quantity = quantize_contract_size(
        Decimal("1.23456"),
        metadata,
        environment=Environment.TESTNET,
        hashed_account="sha256:" + "b" * 64,
        now=NOW,
        size_capability=decimal_size_attestation(),
        max_base_exposure=Decimal("1"),
        price=Decimal("65000"),
        fee_rate=Decimal("0.001"),
        max_usdt_all_in=Decimal("100000"),
    )
    assert quantity == Decimal("1.2345")
    with pytest.raises(GateMarketError, match="dust_quantity"):
        quantize_contract_size(
            Decimal("0.00099"),
            metadata,
            environment=Environment.TESTNET,
            hashed_account="sha256:" + "b" * 64,
            now=NOW,
            size_capability=decimal_size_attestation(),
            max_base_exposure=Decimal("1"),
            price=Decimal("65000"),
            fee_rate=Decimal("0.001"),
            max_usdt_all_in=Decimal("100000"),
        )

    with pytest.raises(GateMarketError, match="UNSUPPORTED_SIZE_QUANTUM_CAPABILITY"):
        quantize_contract_size(
            Decimal("1.23456"),
            metadata,
            environment=Environment.TESTNET,
            hashed_account="sha256:" + "b" * 64,
            now=NOW,
            size_capability=Decimal("0.0001"),  # type: ignore[arg-type]
            max_base_exposure=Decimal("1"),
            price=Decimal("65000"),
            fee_rate=Decimal("0.001"),
            max_usdt_all_in=Decimal("100000"),
        )

    for malformed in (
        decimal_size_attestation(contract="ETH_USDT"),
        decimal_size_attestation(environment=Environment.LIVE),
        decimal_size_attestation(hashed_account="sha256:" + "c" * 64),
        decimal_size_attestation(expires_at=NOW - timedelta(seconds=1)),
        decimal_size_attestation(evidence_hash="sha256:" + "0" * 64),
    ):
        with pytest.raises(GateMarketError, match="UNSUPPORTED_SIZE_QUANTUM_CAPABILITY"):
            quantize_contract_size(
                Decimal("1.23456"),
                metadata,
                environment=Environment.TESTNET,
                hashed_account="sha256:" + "b" * 64,
                now=NOW,
                size_capability=malformed,
                max_base_exposure=Decimal("1"),
                price=Decimal("65000"),
                fee_rate=Decimal("0.001"),
                max_usdt_all_in=Decimal("100000"),
            )


@pytest.mark.contract
def test_integer_contract_size_rounds_toward_zero_and_enforces_bounds_and_budget() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")

    def size(
        value: str,
        *,
        max_base_exposure: str = "0.001",
        max_usdt_all_in: str = "100",
    ) -> Decimal:
        return quantize_contract_size(
            Decimal(value),
            metadata,
            environment=Environment.TESTNET,
            hashed_account="sha256:" + "b" * 64,
            now=NOW,
            size_capability=None,
            max_base_exposure=Decimal(max_base_exposure),
            price=Decimal("65000"),
            fee_rate=Decimal("0.001"),
            max_usdt_all_in=Decimal(max_usdt_all_in),
        )

    assert size("2.9") == Decimal("2")
    assert size("-2.9") == Decimal("-2")

    with pytest.raises(GateMarketError, match="dust_quantity"):
        size("0.9")
    with pytest.raises(GateMarketError, match="quantity_out_of_bounds"):
        size("101")
    with pytest.raises(GateMarketError, match="base_exposure_budget_exceeded"):
        size("2", max_base_exposure="0.00015")
    with pytest.raises(GateMarketError, match="quantity_rejected"):
        size("NaN")
    with pytest.raises(GateMarketError, match="positive_base_exposure_budget_required"):
        size("2", max_base_exposure="0")
    with pytest.raises(GateMarketError, match="usdt_all_in_budget_exceeded"):
        size("2", max_usdt_all_in="13")


@pytest.mark.contract
async def test_unsupported_auto_margin_capability_fails_closed_without_fake_field() -> None:
    transport = QueueTransport(
        [
            GateHttpResponse(status_code=200, payload=contract_payload()),
            GateHttpResponse(status_code=200, payload=risk_tiers()),
            GateHttpResponse(status_code=200, payload=position_payload()),
        ]
    )
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: NOW,
    )

    with pytest.raises(GateMarketError, match="UNSUPPORTED_AUTO_ADD_MARGIN_CAPABILITY"):
        await client.configure_perpetual(
            capability=ORDER_CAPABILITY,
            contract="BTC_USDT",
            leverage_range=(Decimal("3"), Decimal("4")),
            risk_policy_max=Decimal("5"),
        )
    assert all(request.method == "GET" for request in transport.requests)


@pytest.mark.contract
@pytest.mark.parametrize("raises", [False, True])
async def test_invalid_or_unavailable_capability_attestation_fails_closed(raises: bool) -> None:
    client, transport = client_with_configuration(
        position_payload(lever="3"),
        capabilities=RejectedCapabilities(raises=raises),
    )

    with pytest.raises(GateMarketError, match="UNSUPPORTED_AUTO_ADD_MARGIN_CAPABILITY"):
        await client.configure_perpetual(
            capability=ORDER_CAPABILITY,
            contract="BTC_USDT",
            leverage_range=(Decimal("3"), Decimal("4")),
            risk_policy_max=Decimal("5"),
        )
    assert len(transport.requests) == 3


@pytest.mark.contract
async def test_initial_position_contract_mismatch_fails_before_capability_and_write() -> None:
    transport = QueueTransport(
        [
            GateHttpResponse(status_code=200, payload=contract_payload()),
            GateHttpResponse(status_code=200, payload=risk_tiers()),
            GateHttpResponse(
                status_code=200,
                payload=position_payload(contract="ETH_USDT"),
            ),
        ]
    )
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: NOW,
        capability_port=VerifiedCapabilities(),
    )

    with pytest.raises(GateMarketError, match="readback_contract_mismatch"):
        await client.configure_perpetual(
            capability=ORDER_CAPABILITY,
            contract="BTC_USDT",
            leverage_range=(Decimal("3"), Decimal("4")),
            risk_policy_max=Decimal("5"),
        )
    assert len(transport.requests) == 3


@pytest.mark.contract
async def test_leverage_isolated_and_current_risk_tier_are_read_back_with_attestation() -> None:
    capabilities = VerifiedCapabilities()
    client, transport = client_with_configuration(
        position_payload(lever="3"),
        capabilities=capabilities,
    )

    readback = await client.configure_perpetual(
        capability=ORDER_CAPABILITY,
        contract="BTC_USDT",
        leverage_range=(Decimal("3"), Decimal("4")),
        risk_policy_max=Decimal("5"),
    )

    assert readback.leverage == Decimal("3")
    assert readback.risk_tier_max_leverage == Decimal("5")
    assert readback.margin_mode == "isolated"
    assert capabilities.contracts == ["BTC_USDT"]
    assert [(request.method, request.path, request.query) for request in transport.requests] == [
        ("GET", "/futures/usdt/contracts/BTC_USDT", ""),
        ("GET", "/futures/usdt/risk_limit_tiers", "contract=BTC_USDT"),
        ("GET", "/futures/usdt/positions/BTC_USDT", ""),
        ("POST", "/futures/usdt/positions/BTC_USDT/leverage", "leverage=3"),
        ("GET", "/futures/usdt/positions/BTC_USDT", ""),
    ]


@pytest.mark.contract
@pytest.mark.parametrize(
    ("final_position", "error_code"),
    [
        (position_payload(lever="4"), "leverage_readback_mismatch"),
        (position_payload(lever="3", pos_margin_mode="cross"), "isolated_readback_required"),
        (
            position_payload(
                lever="3",
                risk_limit="30000",
                leverage_max="4",
            ),
            "risk_tier_changed_after_leverage_write",
        ),
        (position_payload(lever="3", leverage_max="4"), "risk_tier_readback_mismatch"),
    ],
)
async def test_post_write_leverage_isolation_and_tier_mismatch_fail_closed(
    final_position: dict[str, object],
    error_code: str,
) -> None:
    client, _ = client_with_configuration(
        final_position,
        capabilities=VerifiedCapabilities(),
    )
    with pytest.raises(GateMarketError, match=error_code):
        await client.configure_perpetual(
            capability=ORDER_CAPABILITY,
            contract="BTC_USDT",
            leverage_range=(Decimal("3"), Decimal("4")),
            risk_policy_max=Decimal("5"),
        )


@pytest.mark.contract
@pytest.mark.parametrize(
    ("mutation_position", "error_code"),
    [
        (position_payload(lever="4"), "leverage_readback_mismatch"),
        (position_payload(lever="3", pos_margin_mode="cross"), "isolated_readback_required"),
        (
            position_payload(lever="3", risk_limit="30000", leverage_max="4"),
            "risk_tier_changed_after_leverage_write",
        ),
    ],
)
async def test_leverage_mutation_response_itself_must_match_authoritative_state(
    mutation_position: dict[str, object],
    error_code: str,
) -> None:
    client, transport = client_with_configuration(
        position_payload(lever="3"),
        capabilities=VerifiedCapabilities(),
        mutation_position=mutation_position,
    )

    with pytest.raises(GateMarketError, match=error_code):
        await client.configure_perpetual(
            capability=ORDER_CAPABILITY,
            contract="BTC_USDT",
            leverage_range=(Decimal("3"), Decimal("4")),
            risk_policy_max=Decimal("5"),
        )
    assert len(transport.requests) == 4


@pytest.mark.contract
@pytest.mark.parametrize(
    "leverage_range",
    [
        (Decimal("0"), Decimal("2")),
        (Decimal("4"), Decimal("3")),
        (Decimal("6"), Decimal("7")),
    ],
)
async def test_invalid_or_out_of_tier_leverage_is_rejected_without_clamping(
    leverage_range: tuple[Decimal, Decimal],
) -> None:
    client, transport = client_with_configuration(
        position_payload(lever="3"),
        capabilities=VerifiedCapabilities(),
    )
    with pytest.raises(GateMarketError, match="leverage_range_rejected"):
        await client.configure_perpetual(
            capability=ORDER_CAPABILITY,
            contract="BTC_USDT",
            leverage_range=leverage_range,
            risk_policy_max=Decimal("5"),
        )
    assert all(request.method == "GET" for request in transport.requests)


@pytest.mark.contract
def test_nonfinite_leverage_policy_is_rejected() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    current = parse_perpetual_readback(position_payload(), parse_risk_tiers(risk_tiers()))
    with pytest.raises(GateMarketError, match="leverage_range_rejected"):
        resolve_leverage(
            (Decimal("NaN"), Decimal("4")),
            metadata=metadata,
            current=current,
            risk_policy_max=Decimal("5"),
        )


@pytest.mark.contract
def test_directional_price_rounding_uses_fresh_tick_metadata() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    assert quantize_entry(Decimal("65000.19"), metadata, OrderSide.BUY) == Decimal("65000.1")
    assert quantize_entry(Decimal("65000.11"), metadata, OrderSide.SELL) == Decimal("65000.2")
    assert quantize_stop(Decimal("64000.01"), metadata, PositionDirection.LONG) == Decimal(
        "64000.1"
    )
    assert quantize_stop(Decimal("66000.09"), metadata, PositionDirection.SHORT) == Decimal(
        "66000.0"
    )


@pytest.mark.contract
async def test_futures_fill_preserves_close_size_role_fee_and_point_fee() -> None:
    identity = close_identity(
        quantity="1",
        price="65000.2",
        side=OrderSide.SELL,
    )
    order = FuturesOrder(
        contract="BTC_USDT",
        size=Decimal("-1"),
        price=Decimal("65000.2"),
        text=identity.client_text,
        reduce_only=True,
    )
    transport = QueueTransport(
        [
            GateHttpResponse(
                status_code=200,
                payload={
                    "id_string": "99887766",
                    "contract": "BTC_USDT",
                    "create_time": NOW.timestamp() + 0.125,
                    "status": "finished",
                    "finish_as": "filled",
                    "size": "-1",
                    "left": "0",
                    "price": "65000.2",
                    "text": identity.client_text,
                    "tif": "gtc",
                    "is_reduce_only": True,
                    "is_close": False,
                },
            ),
            GateHttpResponse(
                status_code=200,
                payload=[
                    {
                        "id": "7001",
                        "contract": "BTC_USDT",
                        "order_id": "99887766",
                        "create_time": NOW.timestamp() + 0.25,
                        "size": "-1",
                        "close_size": "-1",
                        "price": "65000.1",
                        "role": "taker",
                        "fee": "0.125",
                        "point_fee": "2",
                    }
                ],
            ),
            GateHttpResponse(
                status_code=200,
                payload={"contract": "BTC_USDT", "size": "0"},
            ),
        ]
    )
    gate = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: NOW,
    )

    result = await gate.reconcile_futures_order(
        order,
        identity=identity,
        sent_at=NOW,
        request_expiry_ms=int(NOW.timestamp() * 1000) + 30_000,
    )

    fill = result.fills[0]
    assert fill.close_size == Decimal("-1")
    assert fill.role == "taker"
    assert fill.fee == Decimal("0.125")
    assert fill.point_fee == Decimal("2")
    assert fill.settle_currency == "USDT"


@pytest.mark.contract
def test_partial_and_full_close_require_fresh_authority_fence_and_identity_mapping() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    snapshot = FencedPositionSnapshot(
        contract="BTC_USDT",
        size=Decimal("3"),
        observed_at=NOW,
        fencing_token=9,
    )
    partial_identity = close_identity(quantity="1", price="65000.2", side=OrderSide.SELL)
    partial = build_futures_close_order(
        metadata=metadata,
        position=snapshot,
        expected_fencing_token=9,
        now=NOW,
        requested_quantity=Decimal("1.9"),
        full_close=False,
        price=Decimal("65000.11"),
        identity=partial_identity,
    )
    assert partial.size == Decimal("-1")
    assert partial.reduce_only is True
    assert partial.close is False
    assert partial.body == (
        b'{"contract":"BTC_USDT","size":"-1","price":"65000.2","text":"'
        + partial_identity.client_text.encode("ascii")
        + b'","tif":"gtc","reduce_only":true,"close":false}'
    )

    full_identity = close_identity(quantity="3", price="65000.2", side=OrderSide.SELL)
    full = build_futures_close_order(
        metadata=metadata,
        position=snapshot,
        expected_fencing_token=9,
        now=NOW,
        requested_quantity=None,
        full_close=True,
        price=Decimal("65000.11"),
        identity=full_identity,
    )
    assert full.size == Decimal("0")
    assert full.size.is_zero()
    assert not full.size.is_signed()
    assert full.reduce_only is True
    assert full.close is True
    assert full.body == (
        b'{"contract":"BTC_USDT","size":"0","price":"65000.2","text":"'
        + full_identity.client_text.encode("ascii")
        + b'","tif":"gtc","reduce_only":true,"close":true}'
    )

    with pytest.raises(GateMarketError, match="stale_position_snapshot"):
        build_futures_close_order(
            metadata=metadata,
            position=replace(snapshot, observed_at=NOW - timedelta(seconds=11)),
            expected_fencing_token=9,
            now=NOW,
            requested_quantity=None,
            full_close=True,
            price=Decimal("65000.11"),
            identity=full_identity,
        )
    with pytest.raises(GateMarketError, match="stale_fencing_token"):
        build_futures_close_order(
            metadata=metadata,
            position=snapshot,
            expected_fencing_token=10,
            now=NOW,
            requested_quantity=None,
            full_close=True,
            price=Decimal("65000.11"),
            identity=full_identity,
        )


@pytest.mark.contract
def test_close_order_rejects_authority_quantity_and_identity_mismatches() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    snapshot = FencedPositionSnapshot(
        contract="BTC_USDT",
        size=Decimal("3"),
        observed_at=NOW,
        fencing_token=9,
    )
    identity = close_identity(quantity="1", price="65000.2", side=OrderSide.SELL)

    with pytest.raises(GateMarketError, match="position_contract_mismatch"):
        build_futures_close_order(
            metadata=metadata,
            position=replace(snapshot, contract="ETH_USDT"),
            expected_fencing_token=9,
            now=NOW,
            requested_quantity=Decimal("1"),
            full_close=False,
            price=Decimal("65000.11"),
            identity=identity,
        )
    with pytest.raises(GateMarketError, match="open_position_required"):
        build_futures_close_order(
            metadata=metadata,
            position=replace(snapshot, size=Decimal("0")),
            expected_fencing_token=9,
            now=NOW,
            requested_quantity=Decimal("1"),
            full_close=False,
            price=Decimal("65000.11"),
            identity=identity,
        )
    with pytest.raises(GateMarketError, match="partial_close_quantity_required"):
        build_futures_close_order(
            metadata=metadata,
            position=snapshot,
            expected_fencing_token=9,
            now=NOW,
            requested_quantity=None,
            full_close=False,
            price=Decimal("65000.11"),
            identity=identity,
        )
    with pytest.raises(GateMarketError, match="reverse_exposure_prohibited"):
        build_futures_close_order(
            metadata=metadata,
            position=snapshot,
            expected_fencing_token=9,
            now=NOW,
            requested_quantity=Decimal("4"),
            full_close=False,
            price=Decimal("65000.11"),
            identity=identity,
        )
    with pytest.raises(GateMarketError, match="full_close_quantity_must_be_absent"):
        build_futures_close_order(
            metadata=metadata,
            position=snapshot,
            expected_fencing_token=9,
            now=NOW,
            requested_quantity=Decimal("1"),
            full_close=True,
            price=Decimal("65000.11"),
            identity=identity,
        )
    wrong_identity = close_identity(quantity="2", price="65000.2", side=OrderSide.SELL)
    with pytest.raises(GateMarketError, match="logical_close_identity_mismatch"):
        build_futures_close_order(
            metadata=metadata,
            position=snapshot,
            expected_fencing_token=9,
            now=NOW,
            requested_quantity=Decimal("1"),
            full_close=False,
            price=Decimal("65000.11"),
            identity=wrong_identity,
        )


@pytest.mark.contract
def test_short_position_partial_close_has_positive_reduce_only_size() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    snapshot = FencedPositionSnapshot(
        contract="BTC_USDT",
        size=Decimal("-3"),
        observed_at=NOW,
        fencing_token=9,
    )
    identity = close_identity(quantity="1", price="65000.1", side=OrderSide.BUY)

    close = build_futures_close_order(
        metadata=metadata,
        position=snapshot,
        expected_fencing_token=9,
        now=NOW,
        requested_quantity=Decimal("1.9"),
        full_close=False,
        price=Decimal("65000.19"),
        identity=identity,
    )
    assert close.size == Decimal("1")
    assert close.reduce_only is True


@pytest.mark.contract
async def test_reduce_only_order_sends_the_exact_serialized_body_once() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    snapshot = FencedPositionSnapshot(
        contract="BTC_USDT",
        size=Decimal("3"),
        observed_at=NOW,
        fencing_token=9,
    )
    identity = close_identity(quantity="1", price="65000.2", side=OrderSide.SELL)
    close = build_futures_close_order(
        metadata=metadata,
        position=snapshot,
        expected_fencing_token=9,
        now=NOW,
        requested_quantity=Decimal("1.9"),
        full_close=False,
        price=Decimal("65000.11"),
        identity=identity,
    )
    transport = QueueTransport(
        [GateHttpResponse(status_code=201, payload={"id_string": "99887766"})]
    )
    gate = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: NOW,
    )

    result = await gate.create_reduce_only_order(
        close,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=int(NOW.timestamp() * 1000) + 30_000,
    )

    assert result.state is FuturesOrderReconciliationState.SUBMITTED
    assert transport.requests[0].body is close.body
    assert transport.requests[0].path == "/futures/usdt/orders"


@pytest.mark.contract
async def test_full_close_sends_the_exact_serialized_body_once() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    snapshot = FencedPositionSnapshot(
        contract="BTC_USDT",
        size=Decimal("3"),
        observed_at=NOW,
        fencing_token=9,
    )
    identity = close_identity(quantity="3", price="65000.2", side=OrderSide.SELL)
    close = build_futures_close_order(
        metadata=metadata,
        position=snapshot,
        expected_fencing_token=9,
        now=NOW,
        requested_quantity=None,
        full_close=True,
        price=Decimal("65000.11"),
        identity=identity,
    )
    transport = QueueTransport(
        [GateHttpResponse(status_code=201, payload={"id_string": "99887766"})]
    )
    gate = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: NOW,
    )

    result = await gate.create_reduce_only_order(
        close,
        identity=identity,
        capability=ORDER_CAPABILITY,
        request_expiry_ms=int(NOW.timestamp() * 1000) + 30_000,
    )

    assert result.state is FuturesOrderReconciliationState.SUBMITTED
    assert transport.requests[0].body is close.body
    assert transport.requests[0].body == (
        b'{"contract":"BTC_USDT","size":"0","price":"65000.2","text":"'
        + identity.client_text.encode("ascii")
        + b'","tif":"gtc","reduce_only":true,"close":true}'
    )


@pytest.mark.contract
def test_full_close_dto_caches_canonical_zero_for_signed_zero_size() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    identity = close_identity(quantity="3", price="65000.2", side=OrderSide.SELL)
    close = build_futures_close_order(
        metadata=metadata,
        position=FencedPositionSnapshot(
            contract="BTC_USDT",
            size=Decimal("3"),
            observed_at=NOW,
            fencing_token=9,
        ),
        expected_fencing_token=9,
        now=NOW,
        requested_quantity=None,
        full_close=True,
        price=Decimal("65000.11"),
        identity=identity,
    )
    signed_zero_close = replace(close, size=Decimal("-0"))
    assert signed_zero_close.size.is_zero()
    assert signed_zero_close.size.is_signed()

    assert signed_zero_close.body == (
        b'{"contract":"BTC_USDT","size":"0","price":"65000.2","text":"'
        + identity.client_text.encode("ascii")
        + b'","tif":"gtc","reduce_only":true,"close":true}'
    )


@pytest.mark.contract
async def test_signed_zero_full_close_size_is_rejected_before_transport() -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    identity = close_identity(quantity="3", price="65000.2", side=OrderSide.SELL)
    close = build_futures_close_order(
        metadata=metadata,
        position=FencedPositionSnapshot(
            contract="BTC_USDT",
            size=Decimal("3"),
            observed_at=NOW,
            fencing_token=9,
        ),
        expected_fencing_token=9,
        now=NOW,
        requested_quantity=None,
        full_close=True,
        price=Decimal("65000.11"),
        identity=identity,
    )
    signed_zero_close = replace(close, size=Decimal("-0"))
    assert signed_zero_close.size.is_zero()
    assert signed_zero_close.size.is_signed()
    transport = QueueTransport(
        [GateHttpResponse(status_code=201, payload={"id_string": "99887766"})]
    )
    gate = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: NOW,
    )

    with pytest.raises(GateContractError, match="noncanonical_zero"):
        await gate.create_reduce_only_order(
            signed_zero_close,
            identity=identity,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=int(NOW.timestamp() * 1000) + 30_000,
        )
    assert transport.requests == []


@pytest.mark.contract
@pytest.mark.parametrize(
    ("action", "side", "price", "quantity"),
    [
        pytest.param(
            SubmissionAction.CREATE,
            OrderSide.SELL,
            "65000.2",
            "3",
            id="action",
        ),
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.BUY,
            "65000.2",
            "3",
            id="side",
        ),
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.SELL,
            "65000.1",
            "3",
            id="price",
        ),
        pytest.param(
            SubmissionAction.CLOSE,
            OrderSide.SELL,
            "65000.2",
            "2",
            id="quantity",
        ),
    ],
)
async def test_full_close_semantics_must_match_identity_before_transport(
    action: SubmissionAction,
    side: OrderSide,
    price: str,
    quantity: str,
) -> None:
    metadata = select_perpetual([contract_payload()], "BTC_USDT", settle="USDT")
    original_identity = close_identity(
        quantity="3",
        price="65000.2",
        side=OrderSide.SELL,
    )
    close = build_futures_close_order(
        metadata=metadata,
        position=FencedPositionSnapshot(
            contract="BTC_USDT",
            size=Decimal("3"),
            observed_at=NOW,
            fencing_token=9,
        ),
        expected_fencing_token=9,
        now=NOW,
        requested_quantity=None,
        full_close=True,
        price=Decimal("65000.11"),
        identity=original_identity,
    )
    mismatched_identity = close_identity(
        action=action,
        side=side,
        price=price,
        quantity=quantity,
    )
    tampered_close = replace(close, text=mismatched_identity.client_text)
    transport = QueueTransport(
        [GateHttpResponse(status_code=201, payload={"id_string": "99887766"})]
    )
    gate = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: NOW,
    )

    with pytest.raises(GateContractError, match="logical_order_identity_mismatch"):
        await gate.create_reduce_only_order(
            tampered_close,
            identity=mismatched_identity,
            capability=ORDER_CAPABILITY,
            request_expiry_ms=int(NOW.timestamp() * 1000) + 30_000,
        )
    assert transport.requests == []


@pytest.mark.contract
def test_ordinary_client_text_requires_exact_logical_identity_mapping() -> None:
    identity = close_identity(quantity="1", price="65000.2", side=OrderSide.SELL)
    client_text = validate_ordinary_client_text(identity.client_text, identity)
    assert client_text == identity.client_text
    assert client_text.startswith("t-h1")
    assert len(client_text.removeprefix("t-h1")) == 26

    with pytest.raises(GateMarketError, match="logical_client_text_mapping_mismatch"):
        validate_ordinary_client_text(
            "t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
            identity,
        )
    with pytest.raises(GateMarketError, match="logical_client_text_format_required"):
        validate_ordinary_client_text("t-generic", identity)
