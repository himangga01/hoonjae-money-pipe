"""Account-scoped execution control for fail-closed external submissions."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc

if TYPE_CHECKING:
    from money_pipe.execution.outbox import AuthorityEpochs

_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


class ExecutionControlError(SafeDomainError):
    """Execution control evidence is absent, stale, or contradictory."""


class ExecutionControlState(StrEnum):
    """Account-wide permission for new exposure."""

    RUNNING = "RUNNING"
    PAUSE_NEW_EXPOSURE = "PAUSE_NEW_EXPOSURE"
    LATCHED_CRITICAL = "LATCHED_CRITICAL"


@dataclass(frozen=True, slots=True)
class ExecutionAccount:
    """Secret-free account identity used for one canonical execution lock."""

    environment: str
    hashed_account: str

    def __post_init__(self) -> None:
        if self.environment not in {"TESTNET", "LIVE"}:
            raise ExecutionControlError("execution_environment_required")
        if not is_canonical_sha256_reference(self.hashed_account):
            raise ExecutionControlError("canonical_hashed_account_required")


@dataclass(frozen=True, slots=True)
class ExecutionControl:
    """Versioned authority and pause state held under the account lock."""

    account: ExecutionAccount
    state: ExecutionControlState
    live_state: str
    authority: AuthorityEpochs
    incident_epoch: int
    reason: str
    version: int
    updated_at: datetime

    def __post_init__(self) -> None:
        from money_pipe.execution.outbox import AuthorityEpochs

        if not isinstance(self.account, ExecutionAccount):
            raise ExecutionControlError("execution_account_required")
        if not isinstance(self.state, ExecutionControlState):
            raise ExecutionControlError("execution_control_state_required")
        if self.live_state not in {"LOCKED", "UNLOCKED"}:
            raise ExecutionControlError("execution_live_state_required")
        if not isinstance(self.authority, AuthorityEpochs):
            raise ExecutionControlError("execution_authority_required")
        for value in (self.incident_epoch, self.version):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ExecutionControlError("nonnegative_execution_version_required")
        if not isinstance(self.reason, str) or _REASON.fullmatch(self.reason) is None:
            raise ExecutionControlError("canonical_execution_reason_required")
        try:
            ensure_utc(self.updated_at)
        except TypeError, ValueError:
            raise ExecutionControlError("utc_execution_control_time_required") from None

    @property
    def allows_new_exposure(self) -> bool:
        return self.state is ExecutionControlState.RUNNING


@dataclass(frozen=True, slots=True)
class ExecutionIncident:
    """One idempotent account incident correlated without raw identifiers."""

    incident_id: str
    account: ExecutionAccount
    correlation_ref: str
    reason: str
    state: str
    opened_at: datetime
    resolved_at: datetime | None = None

    def __post_init__(self) -> None:
        try:
            parsed = UUID(self.incident_id)
        except AttributeError, TypeError, ValueError:
            raise ExecutionControlError("canonical_execution_incident_id_required") from None
        if str(parsed) != self.incident_id:
            raise ExecutionControlError("canonical_execution_incident_id_required")
        if not isinstance(self.account, ExecutionAccount):
            raise ExecutionControlError("execution_account_required")
        if not is_canonical_sha256_reference(self.correlation_ref):
            raise ExecutionControlError("canonical_incident_correlation_required")
        if not isinstance(self.reason, str) or _REASON.fullmatch(self.reason) is None:
            raise ExecutionControlError("canonical_execution_reason_required")
        if self.state not in {"OPEN", "RESOLVED"}:
            raise ExecutionControlError("execution_incident_state_required")
        opened = ensure_utc(self.opened_at)
        if self.state == "OPEN":
            if self.resolved_at is not None:
                raise ExecutionControlError("execution_incident_resolution_mismatch")
        elif self.resolved_at is None or ensure_utc(self.resolved_at) < opened:
            raise ExecutionControlError("execution_incident_resolution_mismatch")


def pause_new_exposure(
    control: ExecutionControl,
    *,
    reason: str,
    occurred_at: datetime,
) -> ExecutionControl:
    """Idempotently pause new exposure without weakening a critical latch."""
    if not isinstance(control, ExecutionControl):
        raise ExecutionControlError("execution_control_required")
    if not isinstance(reason, str) or _REASON.fullmatch(reason) is None:
        raise ExecutionControlError("canonical_execution_reason_required")
    occurred = ensure_utc(occurred_at)
    if control.state is ExecutionControlState.LATCHED_CRITICAL:
        return control
    if (
        control.state is ExecutionControlState.PAUSE_NEW_EXPOSURE
        and control.reason == reason
    ):
        return control
    return replace(
        control,
        state=ExecutionControlState.PAUSE_NEW_EXPOSURE,
        incident_epoch=control.incident_epoch + 1,
        reason=reason,
        version=control.version + 1,
        updated_at=occurred,
    )


def latch_critical(
    control: ExecutionControl,
    *,
    reason: str,
    occurred_at: datetime,
) -> ExecutionControl:
    """Enter a non-automatic critical latch."""
    if not isinstance(control, ExecutionControl):
        raise ExecutionControlError("execution_control_required")
    if not isinstance(reason, str) or _REASON.fullmatch(reason) is None:
        raise ExecutionControlError("canonical_execution_reason_required")
    occurred = ensure_utc(occurred_at)
    if (
        control.state is ExecutionControlState.LATCHED_CRITICAL
        and control.reason == reason
    ):
        return control
    return replace(
        control,
        state=ExecutionControlState.LATCHED_CRITICAL,
        incident_epoch=control.incident_epoch + 1,
        reason=reason,
        version=control.version + 1,
        updated_at=occurred,
    )


def recover_paused_execution(
    control: ExecutionControl,
    *,
    expected_incident_epoch: int,
    expected_version: int,
    reconciliation_ref: str,
    occurred_at: datetime,
) -> ExecutionControl:
    """Recover only an exactly matched non-critical pause with reconciliation evidence."""
    if not isinstance(control, ExecutionControl):
        raise ExecutionControlError("execution_control_required")
    if control.state is ExecutionControlState.LATCHED_CRITICAL:
        raise ExecutionControlError("critical_latch_requires_explicit_closure")
    if control.state is not ExecutionControlState.PAUSE_NEW_EXPOSURE:
        raise ExecutionControlError("paused_execution_control_required")
    if (
        expected_incident_epoch != control.incident_epoch
        or expected_version != control.version
    ):
        raise ExecutionControlError("stale_execution_recovery")
    if not is_canonical_sha256_reference(reconciliation_ref):
        raise ExecutionControlError("canonical_reconciliation_ref_required")
    return replace(
        control,
        state=ExecutionControlState.RUNNING,
        reason="reconciled",
        version=control.version + 1,
        updated_at=ensure_utc(occurred_at),
    )
