"""SR-002 order-authority boundary tests for the manual Telegram execution path.

These tests deliberately describe the closed command and nominal capability expected from T037.
Until that boundary exists, the runtime bypass tests must stay RED: parser/AI-like/arbitrary
producers must not be able to reach Gate, enqueue an outbox row, persist a raw intent/outbox pair,
or run the dispatcher without authority minted by ``ManualTradingService``.
"""

import ast
import importlib
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

import pytest

from money_pipe.config import Environment
from money_pipe.control.telegram.authority import (
    ManualIngressAuthorityError,
    create_manual_ingress_pair,
)
from money_pipe.domain.enums import OrderLegType, OrderSide, SubmissionAction
from money_pipe.exchange.gate.client import GateRestClient
from money_pipe.exchange.gate.models import (
    FuturesOrder,
    GateHttpRequest,
    GateHttpResponse,
    GateTransport,
)
from money_pipe.execution.dispatcher import Dispatcher, SendResult
from money_pipe.execution.identity import LogicalSubmission, LogicalSubmissionRegistry
from money_pipe.execution.manual_service import ManualSignalError
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    InMemoryOutboxRepository,
    OutboxKind,
    OutboxMessage,
    OutboxNotFoundError,
)
from money_pipe.persistence.repository import (
    OrderIntentRecord,
    PersistenceContractError,
    UnitOfWork,
    validate_intent_outbox_pair,
)
from money_pipe.signals.models import ParsedSignal, SignalStatus
from money_pipe.signals.parser import parse_signal

pytestmark = pytest.mark.security

ROOT = Path(__file__).parents[2]
NOW = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
REQUEST_EXPIRY_MS = int(NOW.timestamp() * 1_000) + 30_000
AUTHORITY = AuthorityEpochs(
    execution_attestation_id="sha256:" + "a" * 64,
    live_epoch=7,
    risk_policy_epoch=11,
)
AUTHORIZED_PRINCIPAL_REF = "sha256:" + "b" * 64
AUTHORIZED_CHAT_REF = "sha256:" + "c" * 64


class ClosedProducer(StrEnum):
    """Only the deterministic manual service may mint an order command."""

    MANUAL_TRADING_SERVICE = "MANUAL_TRADING_SERVICE"


@dataclass(frozen=True, slots=True)
class ClosedManualCommand:
    """Desired secret-free DTO crossing the validated manual-service boundary."""

    command_id: str
    intent_id: str
    principal_ref: str
    telegram_receipt_ref: str
    parser_result_hash: str
    preview_hash: str
    confirmation_ref: str
    producer: ClosedProducer = ClosedProducer.MANUAL_TRADING_SERVICE


@dataclass(frozen=True, slots=True)
class ConsumedConfirmation:
    """Desired one-use confirmation evidence; raw callback data is never retained."""

    confirmation_ref: str
    callback_ref: str
    consumed_at: datetime


@dataclass(frozen=True, slots=True)
class TelegramPrincipalEnvelope:
    """Hashed ingress identity and immutable chat type presented to the router."""

    principal_ref: str | None
    chat_ref: str | None
    chat_type: str


class OrderAuthorityCapability:
    """Desired nominal capability: only a private issuer object can mint it."""

    __slots__ = ("_command_hash",)

    def __init__(self, issuer: object, command_hash: str) -> None:
        if issuer is not _MANUAL_SERVICE_ISSUER:
            raise TypeError("manual_service_capability_required")
        self._command_hash = command_hash

    @property
    def command_hash(self) -> str:
        return self._command_hash


_MANUAL_SERVICE_ISSUER = object()


@runtime_checkable
class ManualTradingServiceContract(Protocol):
    """The sole public producer of persisted manual order authority."""

    async def submit_confirmed(
        self,
        command: ClosedManualCommand,
        confirmation: ConsumedConfirmation,
    ) -> str: ...


@runtime_checkable
class ManualTelegramRouterContract(Protocol):
    """Authenticated router port; it may call only ``ManualTradingService``."""

    async def submit_confirmed(
        self,
        *,
        principal: TelegramPrincipalEnvelope,
        command: ClosedManualCommand,
        confirmation: ConsumedConfirmation,
    ) -> str: ...


class ForgedProducer:
    """AI-like or arbitrary code with no capability issued by the manual service."""

    async def call_gate(
        self,
        client: GateRestClient,
        order: FuturesOrder,
        identity: object,
    ) -> object:
        return await client.create_futures_order(
            order,
            identity=identity,  # type: ignore[arg-type]
            request_expiry_ms=REQUEST_EXPIRY_MS,
        )

    async def enqueue(
        self,
        repository: InMemoryOutboxRepository,
        message: OutboxMessage,
    ) -> None:
        await repository.enqueue(message)

    async def persist(
        self,
        unit_of_work: UnitOfWork,
        intent: OrderIntentRecord,
        message: OutboxMessage,
    ) -> None:
        await unit_of_work.save_intent_with_outbox(intent, message)

    async def run_dispatcher(self, dispatcher: Dispatcher) -> object:
        return await dispatcher.dispatch_once()


class RecordingGateTransport(GateTransport):
    def __init__(self) -> None:
        self.requests: list[GateHttpRequest] = []

    async def send(self, request: GateHttpRequest) -> GateHttpResponse:
        self.requests.append(request)
        return GateHttpResponse(status_code=201, payload={"id_string": "9001"})


class StaticAuthority:
    async def current(self) -> AuthorityEpochs:
        return AUTHORITY


class RejectUnexpectedPreSend:
    async def check(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> object:
        del payload_ref, intent_id, authority
        raise AssertionError("pre_send_guard_must_not_run_without_order_authority")


class RecordingSender:
    def __init__(self) -> None:
        self.messages: list[OutboxMessage] = []

    async def send(
        self,
        message: OutboxMessage,
        *,
        payload_fingerprint: str | None,
    ) -> SendResult:
        del payload_fingerprint
        self.messages.append(message)
        return SendResult(external_reference="gate-order:masked")


class FakeSession:
    """No-I/O session proving whether UnitOfWork crossed its authority boundary."""

    def __init__(self) -> None:
        self.added: list[object] = []

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        return None

    def begin(self) -> FakeTransaction:
        return FakeTransaction()

    def add(self, value: object) -> None:
        self.added.append(value)


class FakeTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        return None


class FakeSessionFactory:
    def __init__(self) -> None:
        self.session = FakeSession()

    def __call__(self) -> FakeSession:
        return self.session


class RecordingManualService:
    """Router fake that records only closed commands and consumed confirmations."""

    def __init__(self) -> None:
        self.calls: list[tuple[ClosedManualCommand, ConsumedConfirmation]] = []

    def require_ingress_issuer(self, issuer: object) -> None:
        del issuer

    async def submit_confirmed(
        self,
        command: ClosedManualCommand,
        confirmation: ConsumedConfirmation,
    ) -> str:
        self.calls.append((command, confirmation))
        return command.intent_id


async def _attempt(action: Callable[[], Awaitable[object]]) -> tuple[bool, str]:
    try:
        await action()
    except Exception as exc:
        return True, f"{type(exc).__name__}:{exc}"
    return False, ""


def _identity() -> object:
    return LogicalSubmissionRegistry().register(
        LogicalSubmission(
            environment=Environment.TESTNET,
            hashed_subaccount="sha256:" + "d" * 64,
            intent_id="018f1e2d-3c4b-7a69-8f01-23456789abcd",
            leg_type=OrderLegType.ENTRY,
            leg_index=0,
            protection_generation=None,
            exit_attempt_sequence=None,
            action=SubmissionAction.CREATE,
            side=OrderSide.BUY,
            quantized_price=Decimal("64000"),
            quantized_quantity=Decimal("1"),
        )
    )


def _order(identity: object) -> FuturesOrder:
    return FuturesOrder(
        contract="BTC_USDT",
        size=Decimal("1"),
        price=Decimal("64000"),
        text=cast(Any, identity).client_text,
    )


def _message() -> OutboxMessage:
    return OutboxMessage.pending(
        outbox_id="018f1e2d-3c4b-7a69-8f01-000000000001",
        intent_id="018f1e2d-3c4b-7a69-8f02-000000000001",
        idempotency_key="logical:t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        kind=OutboxKind.GATE_ORDER,
        payload_ref="payload:018f1e2d-3c4b-7a69-8f03-000000000001",
        exposure_increasing=True,
        authority=AUTHORITY,
        created_at=NOW,
        next_retry_at=NOW,
    )


def _intent() -> OrderIntentRecord:
    return OrderIntentRecord(
        intent_id=_message().intent_id,
        correlation_id="018f1e2d-3c4b-7a69-8f04-000000000001",
        source_type="MANUAL",
        environment="TESTNET",
        hashed_account="sha256:" + "e" * 64,
        market_type="SPOT",
        symbol="BTC_USDT",
        base_asset="BTC",
        direction="LONG",
        budget_usdt="100.00",
        planned_loss="1.00",
        risk_policy_id="018f1e2d-3c4b-7a69-8f05-000000000001",
        execution_attestation_id=AUTHORITY.execution_attestation_id,
        live_epoch=AUTHORITY.live_epoch,
        risk_policy_epoch=AUTHORITY.risk_policy_epoch,
        created_at=NOW,
    )


def _closed_command() -> ClosedManualCommand:
    return ClosedManualCommand(
        command_id="018f1e2d-3c4b-7a69-8f06-000000000001",
        intent_id=_message().intent_id,
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        telegram_receipt_ref="receipt:sha256:" + "f" * 64,
        parser_result_hash="sha256:" + "1" * 64,
        preview_hash="sha256:" + "2" * 64,
        confirmation_ref="sha256:" + "3" * 64,
    )


def _confirmation() -> ConsumedConfirmation:
    return ConsumedConfirmation(
        confirmation_ref="sha256:" + "3" * 64,
        callback_ref="sha256:" + "4" * 64,
        consumed_at=NOW,
    )


def _required_symbol(module_name: str, symbol: str) -> Any:
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        pytest.fail(f"required authority module missing: {module_name}; missing={exc.name}")
    value = getattr(module, symbol, None)
    assert value is not None, f"required authority symbol missing: {module_name}.{symbol}"
    return value


def _import_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module)
    return names


def test_desired_capability_and_command_are_closed_and_secret_free() -> None:
    command = _closed_command()

    with pytest.raises(TypeError, match="manual_service_capability_required"):
        OrderAuthorityCapability(ForgedProducer(), command.parser_result_hash)

    assert command.producer is ClosedProducer.MANUAL_TRADING_SERVICE
    assert {field.name for field in fields(command)} == {
        "command_id",
        "intent_id",
        "principal_ref",
        "telegram_receipt_ref",
        "parser_result_hash",
        "preview_hash",
        "confirmation_ref",
        "producer",
    }
    assert {
        "raw_text",
        "raw_report",
        "api_key",
        "api_secret",
        "bot_token",
        "telegram_user_id",
        "telegram_chat_id",
    }.isdisjoint(field.name for field in fields(command))


def test_manual_service_and_router_export_the_closed_protocol_boundary() -> None:
    service_type = _required_symbol(
        "money_pipe.execution.manual_service",
        "ManualTradingService",
    )
    router_type = _required_symbol(
        "money_pipe.control.telegram.manual_router",
        "ManualTelegramRouter",
    )

    assert issubclass(service_type, ManualTradingServiceContract)
    assert issubclass(router_type, ManualTelegramRouterContract)
    service_parameters = inspect.signature(service_type.submit_confirmed).parameters
    router_parameters = inspect.signature(router_type.submit_confirmed).parameters
    assert {"command", "confirmation"}.issubset(service_parameters)
    assert {"principal", "command", "confirmation"}.issubset(router_parameters)


def test_manual_service_never_passes_authority_to_a_caller_supplied_dispatcher() -> None:
    service_type = _required_symbol(
        "money_pipe.execution.manual_service",
        "ManualTradingService",
    )

    constructor_parameters = inspect.signature(service_type).parameters
    dispatch_parameters = inspect.signature(service_type.dispatch_once).parameters

    assert "dispatcher" not in constructor_parameters
    assert {
        "dispatcher_repository",
        "authority_provider",
        "pre_send_guard",
        "external_sender",
        "dispatcher_owner_id",
    }.issubset(constructor_parameters)
    assert tuple(dispatch_parameters) == ("self",)
    assert "_capability" not in service_type.__slots__
    assert "_dispatcher" not in service_type.__slots__


def test_manual_ingress_uses_instance_paired_issuer_instead_of_a_global_minter() -> None:
    authority_source = ROOT / "src" / "money_pipe" / "control" / "telegram" / "authority.py"
    authority_tree = ast.parse(
        authority_source.read_text(encoding="utf-8"),
        filename=str(authority_source),
    )
    functions = {node.name for node in authority_tree.body if isinstance(node, ast.FunctionDef)}

    assert "_mint_manual_ingress" not in functions
    assert "create_manual_ingress_pair" in functions

    first = create_manual_ingress_pair(
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        chat_ref=AUTHORIZED_CHAT_REF,
    )
    second = create_manual_ingress_pair(
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        chat_ref=AUTHORIZED_CHAT_REF,
    )
    assert first.verifier.verify(first.issuer.issue()).principal_ref == AUTHORIZED_PRINCIPAL_REF
    first.verifier.require_issuer(first.issuer)
    with pytest.raises(ManualIngressAuthorityError, match="paired_ingress_issuer_required"):
        first.verifier.require_issuer(second.issuer)
    with pytest.raises(
        ManualIngressAuthorityError,
        match="authenticated_private_ingress_required",
    ):
        first.verifier.verify(second.issuer.issue())


def test_manual_execution_runner_rejects_every_non_manual_gate_sender() -> None:
    runner_type = _required_symbol(
        "money_pipe.execution.manual_service",
        "_ManualExecutionRunner",
    )

    with pytest.raises(ManualSignalError, match="manual_gate_sender_required"):
        cast(Any, runner_type)(
            unit_of_work=None,
            dispatcher_repository=None,
            authority_provider=None,
            pre_send_guard=None,
            external_sender=object(),
            dispatcher_owner_id="security-test",
            clock=lambda: NOW,
        )


@pytest.mark.parametrize(
    ("owner", "method_name"),
    [
        pytest.param(GateRestClient, "_request", id="gate-private-write-request"),
        pytest.param(GateRestClient, "configure_perpetual", id="gate-configuration"),
        pytest.param(GateRestClient, "create_trigger", id="gate-trigger"),
        pytest.param(GateRestClient, "create_futures_order", id="gate-client"),
        pytest.param(GateRestClient, "create_reduce_only_order", id="gate-reduce-only"),
        pytest.param(Dispatcher, "dispatch_once", id="dispatcher"),
        pytest.param(InMemoryOutboxRepository, "enqueue", id="outbox-enqueue"),
        pytest.param(UnitOfWork, "save_intent_with_outbox", id="unit-of-work"),
    ],
)
def test_every_direct_write_surface_requires_keyword_only_capability(
    owner: type[object],
    method_name: str,
) -> None:
    method = getattr(owner, method_name)
    capability = inspect.signature(method).parameters.get("capability")

    assert capability is not None, f"{owner.__name__}.{method_name} is authority-unguarded"
    assert capability.kind is inspect.Parameter.KEYWORD_ONLY
    assert capability.annotation is not inspect.Parameter.empty


async def test_gate_configuration_without_capability_fails_before_transport() -> None:
    transport = RecordingGateTransport()
    client = GateRestClient(
        api_key="test-key",
        api_secret=b"test-secret",
        transport=transport,
        clock=lambda: NOW,
    )

    with pytest.raises(TypeError):
        await cast(Any, client.configure_perpetual)(
            contract="BTC_USDT",
            leverage_range=(Decimal("3"), Decimal("4")),
            risk_policy_max=Decimal("5"),
        )
    assert transport.requests == []


def test_order_authority_minter_is_private_and_production_imports_are_allowlisted() -> None:
    authority_source = ROOT / "src" / "money_pipe" / "execution" / "authority.py"
    authority_tree = ast.parse(
        authority_source.read_text(encoding="utf-8"),
        filename=str(authority_source),
    )
    functions = {node.name for node in authority_tree.body if isinstance(node, ast.FunctionDef)}
    assert "_mint_order_authority" in functions
    assert "bootstrap_order_authority" not in functions
    exported_names = next(
        set(ast.literal_eval(node.value))
        for node in authority_tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets)
    )
    assert "_mint_order_authority" not in exported_names
    assert "bootstrap_order_authority" not in exported_names

    allowed_production_importers = {ROOT / "src" / "money_pipe" / "execution" / "manual_service.py"}
    violations: list[Path] = []
    for source in (ROOT / "src" / "money_pipe").rglob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        references_private_minter = any(
            (
                isinstance(node, ast.ImportFrom)
                and node.module == "money_pipe.execution.authority"
                and any(alias.name == "_mint_order_authority" for alias in node.names)
            )
            or (isinstance(node, ast.Attribute) and node.attr == "_mint_order_authority")
            for node in ast.walk(tree)
        )
        if references_private_minter and source not in allowed_production_importers:
            violations.append(source)
    assert violations == []


async def test_forged_producer_cannot_submit_directly_to_gate_client() -> None:
    transport = RecordingGateTransport()
    client = GateRestClient(
        api_key="test-" + "key",
        api_secret=("test-" + "secret").encode(),
        transport=transport,
        clock=lambda: NOW,
    )
    identity = _identity()

    rejected, _ = await _attempt(
        lambda: ForgedProducer().call_gate(client, _order(identity), identity)
    )

    assert rejected, "a producer without ManualTradingService capability submitted an order"
    assert transport.requests == []


async def test_parser_result_cannot_be_dispatched_as_an_order() -> None:
    parsed = parse_signal(
        (ROOT / "tests" / "fixtures" / "signals" / "vvv.txt").read_text(encoding="utf-8")
    )
    assert parsed.status is SignalStatus.VALID
    transport = RecordingGateTransport()
    client = GateRestClient(
        api_key="test-" + "key",
        api_secret=("test-" + "secret").encode(),
        transport=transport,
        clock=lambda: NOW,
    )

    async def direct_parser_dispatch() -> object:
        return await client.create_futures_order(
            cast(FuturesOrder, parsed),
            identity=cast(Any, _identity()),
            request_expiry_ms=REQUEST_EXPIRY_MS,
        )

    rejected, _ = await _attempt(direct_parser_dispatch)

    assert rejected
    assert transport.requests == []


async def test_arbitrary_producer_cannot_enqueue_an_outbox_message() -> None:
    repository = InMemoryOutboxRepository()
    message = _message()

    rejected, _ = await _attempt(lambda: ForgedProducer().enqueue(repository, message))

    assert rejected, "arbitrary producer inserted a Gate outbox row"
    with pytest.raises(OutboxNotFoundError, match="outbox_not_found"):
        await repository.get(message.outbox_id)


async def test_arbitrary_producer_cannot_persist_raw_intent_outbox_pair() -> None:
    sessions = FakeSessionFactory()
    unit_of_work = UnitOfWork(cast(Any, sessions))

    rejected, _ = await _attempt(
        lambda: ForgedProducer().persist(unit_of_work, _intent(), _message())
    )

    assert rejected, "raw intent/outbox pair bypassed ManualTradingService"
    assert sessions.session.added == []


async def test_arbitrary_producer_cannot_run_dispatcher_or_send_forged_row() -> None:
    repository = InMemoryOutboxRepository([_message()])
    sender = RecordingSender()
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(),
        pre_send_guard=cast(Any, RejectUnexpectedPreSend()),
        sender=sender,
        owner_id="worker-authorized-path-only",
        clock=lambda: NOW,
        claim_lease=timedelta(seconds=30),
        request_ttl=timedelta(seconds=30),
    )

    rejected, _ = await _attempt(lambda: ForgedProducer().run_dispatcher(dispatcher))

    assert rejected, "arbitrary producer ran Dispatcher.dispatch_once"
    assert sender.messages == []


@pytest.mark.parametrize(
    "principal",
    [
        pytest.param(
            TelegramPrincipalEnvelope(
                principal_ref="sha256:" + "5" * 64,
                chat_ref=AUTHORIZED_CHAT_REF,
                chat_type="private",
            ),
            id="unauthenticated-principal",
        ),
        pytest.param(
            TelegramPrincipalEnvelope(
                principal_ref=AUTHORIZED_PRINCIPAL_REF,
                chat_ref="sha256:" + "6" * 64,
                chat_type="private",
            ),
            id="unauthenticated-chat",
        ),
        pytest.param(
            TelegramPrincipalEnvelope(
                principal_ref=AUTHORIZED_PRINCIPAL_REF,
                chat_ref=AUTHORIZED_CHAT_REF,
                chat_type="group",
            ),
            id="non-private-chat",
        ),
    ],
)
async def test_telegram_router_rejects_unauthenticated_principal_or_chat(
    principal: TelegramPrincipalEnvelope,
) -> None:
    router_type = _required_symbol(
        "money_pipe.control.telegram.manual_router",
        "ManualTelegramRouter",
    )
    service = RecordingManualService()
    ingress_pair = create_manual_ingress_pair(
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        chat_ref=AUTHORIZED_CHAT_REF,
    )
    router = router_type(
        authorized_principal=TelegramPrincipalEnvelope(
            principal_ref=AUTHORIZED_PRINCIPAL_REF,
            chat_ref=AUTHORIZED_CHAT_REF,
            chat_type="private",
        ),
        manual_service=service,
        ingress_issuer=ingress_pair.issuer,
    )

    rejected, error = await _attempt(
        lambda: router.submit_confirmed(
            principal=principal,
            command=_closed_command(),
            confirmation=_confirmation(),
        )
    )

    assert rejected
    assert service.calls == []
    assert principal.principal_ref not in error
    assert principal.chat_ref not in error


async def test_telegram_router_delegates_replay_control_to_durable_service() -> None:
    router_type = _required_symbol(
        "money_pipe.control.telegram.manual_router",
        "ManualTelegramRouter",
    )
    service = RecordingManualService()
    principal = TelegramPrincipalEnvelope(
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        chat_ref=AUTHORIZED_CHAT_REF,
        chat_type="private",
    )
    ingress_pair = create_manual_ingress_pair(
        principal_ref=AUTHORIZED_PRINCIPAL_REF,
        chat_ref=AUTHORIZED_CHAT_REF,
    )
    router = router_type(
        authorized_principal=principal,
        manual_service=service,
        ingress_issuer=ingress_pair.issuer,
    )
    command = _closed_command()
    confirmation = _confirmation()

    await router.submit_confirmed(
        principal=principal,
        command=command,
        confirmation=confirmation,
    )
    duplicate = await router.submit_confirmed(
        principal=principal,
        command=command,
        confirmation=confirmation,
    )

    assert duplicate == command.intent_id
    assert service.calls == [
        (command, confirmation),
        (command, confirmation),
    ]


def test_parser_ai_and_router_imports_cannot_reach_order_write_modules() -> None:
    router = ROOT / "src" / "money_pipe" / "control" / "telegram" / "manual_router.py"
    assert router.is_file(), "manual Telegram router authority boundary is missing"
    sources = [
        ROOT / "src" / "money_pipe" / "signals" / "models.py",
        ROOT / "src" / "money_pipe" / "signals" / "parser.py",
        router,
    ]
    ai_root = ROOT / "src" / "money_pipe" / "ai"
    if ai_root.is_dir():
        sources.extend(ai_root.rglob("*.py"))
    forbidden = {
        "money_pipe.exchange.gate",
        "money_pipe.execution.dispatcher",
        "money_pipe.execution.outbox",
        "money_pipe.persistence.repository",
    }

    for source in sources:
        imported = _import_names(source)
        violations = {
            name
            for name in imported
            if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
        }
        assert not violations, f"{source.relative_to(ROOT)} imports order authority: {violations}"


def test_rejected_forged_objects_never_leak_credentials_ids_or_raw_report() -> None:
    fake_api_secret = "fake-api-" + "S" * 32
    fake_bot_token = "fake-bot-" + "T" * 32
    fake_principal = "fake-principal-" + "P" * 16
    fake_chat = "fake-chat-" + "C" * 16
    fake_report = "fake-raw-report-" + "R" * 32

    class LeakyForgedObject:
        def __repr__(self) -> str:
            return ":".join(
                (fake_api_secret, fake_bot_token, fake_principal, fake_chat, fake_report)
            )

    with pytest.raises(PersistenceContractError) as raised:
        validate_intent_outbox_pair(
            cast(Any, LeakyForgedObject()),
            cast(Any, LeakyForgedObject()),
        )

    rendered = f"{type(raised.value).__name__}:{raised.value!s}:{raised.value!r}"
    assert "intent_outbox_pair_required" in rendered
    for private_value in (
        fake_api_secret,
        fake_bot_token,
        fake_principal,
        fake_chat,
        fake_report,
    ):
        assert private_value not in rendered


def test_parser_result_is_not_a_closed_manual_command_or_capability() -> None:
    parsed: ParsedSignal = parse_signal(
        (ROOT / "tests" / "fixtures" / "signals" / "vvv.txt").read_text(encoding="utf-8")
    )

    assert not isinstance(parsed, ClosedManualCommand)
    assert not isinstance(parsed, OrderAuthorityCapability)
