"""Immutable, content-addressed promotion evidence snapshots."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal
from enum import Enum
from typing import Any

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import canonical_decimal_text


def _require_hash(value: str) -> None:
    if not is_canonical_sha256_reference(value):
        raise ValueError("canonical_sha256_reference_required")


def _require_decimal(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("finite_decimal_required")


def _require_nonnegative_integer(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("nonnegative_integer_required")


def _canonical_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return canonical_decimal_text(value)
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {
            item.name: _canonical_value(getattr(value, item.name))
            for item in fields(value)
        }
    if isinstance(value, (tuple, list)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_canonical_value(item) for item in value)
    return value


def content_hash(value: object) -> str:
    """Hash one frozen evidence value using stable JSON and exact Decimal text."""
    payload = json.dumps(
        _canonical_value(value),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


@dataclass(frozen=True, slots=True)
class EvidenceHashes:
    """All immutable components whose change requires a new promotion."""

    dataset_hash: str
    strategy_hash: str
    risk_policy_hash: str
    backtest_hash: str
    score_formula_hash: str
    scorecard_hash: str
    promotion_policy_hash: str
    registry_hash: str

    def __post_init__(self) -> None:
        for item in fields(self):
            _require_hash(getattr(self, item.name))

    @property
    def binding_hash(self) -> str:
        return content_hash(self)


@dataclass(frozen=True, slots=True)
class ApprovalEvidence:
    """Opaque immutable reference to a separate authorized-user approval."""

    approval_event_hash: str

    def __post_init__(self) -> None:
        _require_hash(self.approval_event_hash)


@dataclass(frozen=True, slots=True)
class SafetyIncidentCounts:
    """Promotion-blocking safety events observed in one evidence window."""

    duplicate_orders: int = 0
    unresolved_mismatches: int = 0
    secret_exposures: int = 0
    forced_liquidations: int = 0
    adl_events: int = 0

    def __post_init__(self) -> None:
        for item in fields(self):
            _require_nonnegative_integer(getattr(self, item.name))

    @property
    def total(self) -> int:
        return sum(getattr(self, item.name) for item in fields(self))


@dataclass(frozen=True, slots=True)
class HoldoutEvidence:
    """Untouched final-holdout metrics, independent of aggregate OOS."""

    calendar_days: int
    completed_trades: int
    base_net_return: Decimal
    stress_net_returns: tuple[Decimal, ...]
    profit_factor: Decimal
    sharpe: Decimal
    max_drawdown: Decimal
    liquidation_count: int
    adl_count: int

    def __post_init__(self) -> None:
        _require_nonnegative_integer(self.calendar_days)
        _require_nonnegative_integer(self.completed_trades)
        _require_nonnegative_integer(self.liquidation_count)
        _require_nonnegative_integer(self.adl_count)
        for value in (
            self.base_net_return,
            *self.stress_net_returns,
            self.profit_factor,
            self.sharpe,
            self.max_drawdown,
        ):
            _require_decimal(value)


@dataclass(frozen=True, slots=True)
class RegistryEvidence:
    """VR-013 preregistration, completion, and matrix integrity results."""

    preregistered: bool
    all_attempts_complete: bool
    sequence_matches: bool
    code_and_data_match: bool
    matrix_hash_matches: bool

    @property
    def complete(self) -> bool:
        return all(
            (
                self.preregistered,
                self.all_attempts_complete,
                self.sequence_matches,
                self.code_and_data_match,
                self.matrix_hash_matches,
            )
        )


@dataclass(frozen=True, slots=True)
class TestnetEvidence:
    """Execution evidence bound to one immutable attestation tuple."""

    calendar_days: int
    completed_count: int
    net_return: Decimal
    safety: SafetyIncidentCounts
    execution_attestation_id: str
    live_epoch: int
    risk_policy_epoch: int
    audit_hash: str
    scenarios: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _require_nonnegative_integer(self.calendar_days)
        _require_nonnegative_integer(self.completed_count)
        _require_decimal(self.net_return)
        _require_hash(self.execution_attestation_id)
        _require_nonnegative_integer(self.live_epoch)
        _require_nonnegative_integer(self.risk_policy_epoch)
        _require_hash(self.audit_hash)
        if any(not item for item in self.scenarios):
            raise ValueError("nonempty_scenario_required")


@dataclass(frozen=True, slots=True)
class AutomatedPromotionEvidence:
    """Complete automated-strategy evidence evaluated without research imports."""

    hashes: EvidenceHashes
    positive_folds: int
    total_folds: int
    dsr_probability: Decimal
    pbo: Decimal
    frozen_score: Decimal
    holdout: HoldoutEvidence
    registry: RegistryEvidence
    testnet: TestnetEvidence | None = None
    bounded_exposure_usdt: Decimal | None = None
    approval: ApprovalEvidence | None = None

    def __post_init__(self) -> None:
        _require_nonnegative_integer(self.positive_folds)
        _require_nonnegative_integer(self.total_folds)
        for value in (self.dsr_probability, self.pbo, self.frozen_score):
            _require_decimal(value)
        if self.bounded_exposure_usdt is not None:
            _require_decimal(self.bounded_exposure_usdt)

    @property
    def content_hash(self) -> str:
        return content_hash(self)


@dataclass(frozen=True, slots=True)
class ManualPromotionEvidence:
    """Manual live-engine evidence kept separate from strategy profitability."""

    hashes: EvidenceHashes
    testnet: TestnetEvidence
    approval: ApprovalEvidence | None

    @property
    def content_hash(self) -> str:
        return content_hash(self)
