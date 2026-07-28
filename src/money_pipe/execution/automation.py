"""Testnet-only scheduler for immutable automated strategy artifacts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from money_pipe.config import Environment, is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.domain.values import ensure_utc
from money_pipe.promotion.evidence import EvidenceHashes, content_hash


class AutomationError(PermissionError):
    """Fail-closed automated execution rejection."""


@dataclass(frozen=True, slots=True)
class ImmutableStrategyArtifact:
    """Approved strategy and policy provenance used by every generated intent."""

    hashes: EvidenceHashes
    environment: Environment
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    max_intent_exposure_usdt: Decimal
    max_planned_loss_usdt: Decimal

    def __post_init__(self) -> None:
        if not is_canonical_sha256_reference(self.execution_attestation_id):
            raise ValueError("execution_attestation_hash_required")
        for value in (self.live_epoch, self.risk_policy_epoch):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("nonnegative_epoch_required")
        for value in (
            self.max_intent_exposure_usdt,
            self.max_planned_loss_usdt,
        ):
            if (
                not isinstance(value, Decimal)
                or not value.is_finite()
                or value <= 0
            ):
                raise ValueError("positive_exposure_limit_required")
        if self.max_planned_loss_usdt > self.max_intent_exposure_usdt:
            raise ValueError("planned_loss_limit_exceeds_exposure_limit")

    @property
    def artifact_hash(self) -> str:
        return content_hash(self)


@dataclass(frozen=True, slots=True)
class AutomatedIntentRequest:
    """Deterministic policy input for one testnet intent."""

    symbol: str
    market: MarketType
    direction: PositionDirection
    exposure_usdt: Decimal
    planned_loss_usdt: Decimal

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValueError("symbol_required")
        for value in (self.exposure_usdt, self.planned_loss_usdt):
            if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
                raise ValueError("nonnegative_finite_amount_required")
        if self.exposure_usdt <= 0:
            raise ValueError("positive_exposure_required")
        if self.planned_loss_usdt > self.exposure_usdt:
            raise ValueError("planned_loss_exceeds_exposure")


@dataclass(frozen=True, slots=True)
class AutomatedIntent:
    """Persistable testnet intent carrying complete immutable provenance."""

    intent_id: str
    environment: Environment
    symbol: str
    market: MarketType
    direction: PositionDirection
    exposure_usdt: Decimal
    planned_loss_usdt: Decimal
    hashes: EvidenceHashes
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    promotion_decision_hash: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ActiveAutomation:
    """One active testnet strategy binding."""

    activation_hash: str
    artifact: ImmutableStrategyArtifact
    promotion_decision_hash: str
    activated_at: datetime

    @property
    def environment(self) -> Environment:
        return self.artifact.environment


class AutomationScheduler:
    """Create intents only; external order submission remains outside this component."""

    __slots__ = ("_active", "_sequence", "_service_capability")

    def __init__(self) -> None:
        self._active: ActiveAutomation | None = None
        self._sequence = 0
        self._service_capability: object | None = None

    def _bind_service(self, capability: object) -> None:
        if capability is None:
            raise AutomationError("automation_service_capability_required")
        if (
            self._service_capability is not None
            and self._service_capability is not capability
        ):
            raise AutomationError("automation_scheduler_already_managed")
        self._service_capability = capability

    def _require_service_capability(self, capability: object | None) -> None:
        if (
            self._service_capability is not None
            and capability is not self._service_capability
        ):
            raise AutomationError("automation_service_capability_required")

    @property
    def active(self) -> ActiveAutomation | None:
        return self._active

    @property
    def live_send_count(self) -> int:
        """This testnet-only scheduler has no live sender by construction."""
        return 0

    def activate(
        self,
        artifact: ImmutableStrategyArtifact,
        *,
        promotion_decision_hash: str,
        now: datetime,
        _capability: object | None = None,
    ) -> ActiveAutomation:
        self._require_service_capability(_capability)
        active = self.preview_activation(
            artifact,
            promotion_decision_hash=promotion_decision_hash,
            now=now,
        )
        self._active = active
        self._sequence = 0
        return active

    @staticmethod
    def preview_activation(
        artifact: ImmutableStrategyArtifact,
        *,
        promotion_decision_hash: str,
        now: datetime,
    ) -> ActiveAutomation:
        """Validate and build an activation without mutating scheduler state."""
        ensure_utc(now)
        if artifact.environment is not Environment.TESTNET:
            raise AutomationError("testnet_only")
        if not is_canonical_sha256_reference(promotion_decision_hash):
            raise ValueError("promotion_decision_hash_required")
        activation_hash = content_hash(
            (artifact, promotion_decision_hash, now.isoformat())
        )
        active = ActiveAutomation(
            activation_hash=activation_hash,
            artifact=artifact,
            promotion_decision_hash=promotion_decision_hash,
            activated_at=now,
        )
        return active

    def stop(self, *, _capability: object | None = None) -> ActiveAutomation | None:
        self._require_service_capability(_capability)
        previous = self._active
        self._active = None
        return previous

    def create_intent(
        self,
        request: AutomatedIntentRequest,
        *,
        now: datetime,
        _capability: object | None = None,
    ) -> AutomatedIntent:
        self._require_service_capability(_capability)
        ensure_utc(now)
        active = self._active
        if active is None:
            raise AutomationError("automation_not_active")
        artifact = active.artifact
        if artifact.environment is not Environment.TESTNET:
            raise AutomationError("testnet_only")
        if request.exposure_usdt > artifact.max_intent_exposure_usdt:
            raise AutomationError("intent_exposure_limit")
        if request.planned_loss_usdt > artifact.max_planned_loss_usdt:
            raise AutomationError("planned_loss_limit")
        self._sequence += 1
        intent_id = content_hash(
            (
                active.activation_hash,
                self._sequence,
                request,
            )
        )
        return AutomatedIntent(
            intent_id=intent_id,
            environment=Environment.TESTNET,
            symbol=request.symbol,
            market=request.market,
            direction=request.direction,
            exposure_usdt=request.exposure_usdt,
            planned_loss_usdt=request.planned_loss_usdt,
            hashes=artifact.hashes,
            execution_attestation_id=artifact.execution_attestation_id,
            live_epoch=artifact.live_epoch,
            risk_policy_epoch=artifact.risk_policy_epoch,
            promotion_decision_hash=active.promotion_decision_hash,
            created_at=now,
        )
