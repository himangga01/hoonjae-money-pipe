"""Live-locked TESTNET-only application assembly without external side effects."""

from dataclasses import dataclass
from pathlib import Path

from money_pipe.config import (
    LIVE_GATE_REST_URL,
    TESTNET_GATE_REST_URL,
    CredentialScope,
    Environment,
    Settings,
)
from money_pipe.control.telegram.router import (
    TelegramCommandRouter,
    TelegramControlPort,
)
from money_pipe.control.telegram.models import AuthorizedTelegramUpdateVerifier
from money_pipe.execution.automation import AutomationScheduler
from money_pipe.promotion.gates import AutomatedPromotionGate, ManualPromotionGate
from money_pipe.promotion.live_activation import LiveActivationService
from money_pipe.promotion.live_lock import LiveLock, LiveState
from money_pipe.promotion.service import (
    InMemoryPromotionRepository,
    PromotionService,
)
from money_pipe.signals.models import ParsedSignal
from money_pipe.signals.parser import parse_signal


class ApplicationAssemblyError(PermissionError):
    """Stable fail-closed application assembly reason."""


@dataclass(frozen=True, slots=True)
class OfflineApplication:
    """Pure local capabilities; no network, database, or order-send adapter exists."""

    settings: Settings
    live_lock: LiveLock
    automated_promotion_gate: AutomatedPromotionGate
    manual_promotion_gate: ManualPromotionGate
    promotion_repository: InMemoryPromotionRepository
    automation_scheduler: AutomationScheduler
    promotion_service: PromotionService
    live_activation_service: LiveActivationService
    offline: bool = True
    network_enabled: bool = False
    database_enabled: bool = False
    exchange_send_enabled: bool = False
    telegram_enabled: bool = False

    def __post_init__(self) -> None:
        self.settings.validate_runtime()
        if self.settings.environment is not Environment.TESTNET:
            raise ApplicationAssemblyError("testnet_application_required")
        if (
            self.settings.live_locked is not True
            or self.live_lock.state is not LiveState.LOCKED
        ):
            raise ApplicationAssemblyError("live_locked_application_required")
        if (
            not self.offline
            or self.network_enabled
            or self.database_enabled
            or self.exchange_send_enabled
            or self.telegram_enabled
        ):
            raise ApplicationAssemblyError("offline_adapter_boundary_required")

    @property
    def environment(self) -> Environment:
        return self.settings.environment

    def parse_signal(self, text: object) -> ParsedSignal:
        """Expose the deterministic parser without adding order authority."""
        return parse_signal(text)

    def create_telegram_router(
        self,
        *,
        control: TelegramControlPort,
        update_verifier: AuthorizedTelegramUpdateVerifier,
    ) -> TelegramCommandRouter:
        """Build a pure router whose live-unlock path has no injected evidence."""
        return TelegramCommandRouter(
            control=control,
            update_verifier=update_verifier,
            live_activation=self.live_activation_service,
        )


def build_offline_settings(environment: Environment) -> Settings:
    """Build explicit settings without reading or opening a credential file."""
    if not isinstance(environment, Environment):
        raise ApplicationAssemblyError("environment_required")
    settings = Settings(
        environment=environment,
        credential_scope=(
            CredentialScope.TESTNET
            if environment is Environment.TESTNET
            else CredentialScope.LIVE_SPOT
        ),
        gate_base_url=(
            TESTNET_GATE_REST_URL
            if environment is Environment.TESTNET
            else LIVE_GATE_REST_URL
        ),
        gate_secret_file=Path("offline-secret-reference"),
        live_locked=True,
    )
    settings.validate_runtime()
    return settings


def assemble_testnet_application(
    settings: Settings | None = None,
) -> OfflineApplication:
    """Assemble only a non-submitting TESTNET process graph."""
    selected = settings or build_offline_settings(Environment.TESTNET)
    if selected.environment is not Environment.TESTNET:
        raise ApplicationAssemblyError("testnet_application_required")
    live_lock = LiveLock.locked()
    automated_gate = AutomatedPromotionGate()
    promotion_repository = InMemoryPromotionRepository()
    automation_scheduler = AutomationScheduler()
    return OfflineApplication(
        settings=selected,
        live_lock=live_lock,
        automated_promotion_gate=automated_gate,
        manual_promotion_gate=ManualPromotionGate(),
        promotion_repository=promotion_repository,
        automation_scheduler=automation_scheduler,
        promotion_service=PromotionService(
            live_lock,
            automation_scheduler,
            promotion_repository,
            gate=automated_gate,
        ),
        live_activation_service=LiveActivationService(
            live_lock=live_lock,
            promotion_repository=promotion_repository,
        ),
    )


def create_app(
    *,
    environment: Environment = Environment.TESTNET,
    offline: bool = True,
) -> OfflineApplication:
    """Public factory that cannot assemble live or externally connected modes."""
    if offline is not True:
        raise ApplicationAssemblyError("offline_mode_required")
    if environment is not Environment.TESTNET:
        raise ApplicationAssemblyError("testnet_application_required")
    return assemble_testnet_application(build_offline_settings(environment))
