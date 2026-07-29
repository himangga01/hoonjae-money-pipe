"""Account-locked SQLAlchemy adapter for promotion and step-up security state."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.values import ensure_utc
from money_pipe.persistence.models import (
    ExecutionControlRow,
    ExecutionIncidentRow,
    PromotionSecurityStateRow,
)
from money_pipe.promotion.state import (
    PromotionLiveState,
    PromotionSecurityState,
    StoredStepUpChallenge,
)


class PromotionStatePersistenceError(RuntimeError):
    """Durable promotion state is absent, conflicting, or unavailable."""


class SqlAlchemyPromotionStateStore:
    """Share one advisory lock and execution-control row with every sender."""

    __slots__ = ("_clock", "_environment", "_hashed_account", "_sessions")

    def __init__(
        self,
        sessions: Callable[[], Session],
        *,
        environment: str,
        hashed_account: str,
        clock: Callable[[], datetime],
    ) -> None:
        if not callable(sessions) or not callable(clock):
            raise TypeError("promotion_state_store_dependencies_required")
        if environment not in {"TESTNET", "LIVE"}:
            raise PromotionStatePersistenceError("execution_environment_required")
        if not is_canonical_sha256_reference(hashed_account):
            raise PromotionStatePersistenceError(
                "canonical_hashed_account_required"
            )
        self._sessions = sessions
        self._environment = environment
        self._hashed_account = hashed_account
        self._clock = clock

    @classmethod
    def initialize_locked(
        cls,
        sessions: Callable[[], Session],
        *,
        environment: str,
        hashed_account: str,
        execution_attestation_id: str,
        live_epoch: int,
        risk_policy_epoch: int,
        clock: Callable[[], datetime],
    ) -> SqlAlchemyPromotionStateStore:
        """Create exactly one locked state matching the current send fence."""
        if not is_canonical_sha256_reference(execution_attestation_id):
            raise PromotionStatePersistenceError("attestation_hash_required")
        if (
            isinstance(live_epoch, bool)
            or not isinstance(live_epoch, int)
            or live_epoch < 0
            or isinstance(risk_policy_epoch, bool)
            or not isinstance(risk_policy_epoch, int)
            or risk_policy_epoch < 0
        ):
            raise PromotionStatePersistenceError("nonnegative_epochs_required")
        store = cls(
            sessions,
            environment=environment,
            hashed_account=hashed_account,
            clock=clock,
        )
        now = ensure_utc(clock())
        state = PromotionSecurityState(
            live_state=PromotionLiveState.LOCKED,
            live_epoch=live_epoch,
            risk_policy_epoch=risk_policy_epoch,
            reason_code="default_locked",
            execution_attestation_id=execution_attestation_id,
        )
        state.validate()
        try:
            with sessions() as session, session.begin():
                _lock_account(session, environment, hashed_account)
                control = _control_row(
                    session,
                    environment,
                    hashed_account,
                )
                if control is None:
                    raise PromotionStatePersistenceError(
                        "execution_control_required"
                    )
                if (
                    control.execution_attestation_id
                    != execution_attestation_id
                    or control.live_epoch != live_epoch
                    or control.risk_policy_epoch != risk_policy_epoch
                    or control.live_state != "LOCKED"
                ):
                    raise PromotionStatePersistenceError(
                        "promotion_execution_authority_mismatch"
                    )
                existing = _state_row(
                    session,
                    environment,
                    hashed_account,
                )
                if existing is None:
                    session.add(
                        PromotionSecurityStateRow(
                            promotion_security_state_id=str(
                                uuid5(
                                    NAMESPACE_URL,
                                    "money-pipe:promotion-security-state:"
                                    f"{environment}:{hashed_account}",
                                )
                            ),
                            environment=environment,
                            hashed_account=hashed_account,
                            state_json=_serialize_state(state),
                            live_state=state.live_state.value,
                            execution_attestation_id=execution_attestation_id,
                            live_epoch=live_epoch,
                            risk_policy_epoch=risk_policy_epoch,
                            version=0,
                            updated_at=now,
                        )
                    )
                elif (
                    existing.execution_attestation_id
                    != execution_attestation_id
                    or existing.live_epoch != live_epoch
                    or existing.risk_policy_epoch != risk_policy_epoch
                    or existing.live_state != PromotionLiveState.LOCKED.value
                ):
                    raise PromotionStatePersistenceError(
                        "promotion_state_already_initialized"
                    )
        except PromotionStatePersistenceError:
            raise
        except SQLAlchemyError:
            raise PromotionStatePersistenceError(
                "promotion_state_repository_unavailable"
            ) from None
        return store

    @contextmanager
    def transaction(self) -> Iterator[PromotionSecurityState]:
        """Lock, load, validate, and atomically synchronize execution control."""
        try:
            with self._sessions() as session, session.begin():
                _lock_account(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                row = _state_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                if row is None:
                    raise PromotionStatePersistenceError(
                        "promotion_state_not_initialized"
                    )
                state = _deserialize_state(row.state_json)
                original_json = row.state_json
                original_attestation = row.execution_attestation_id
                original_live_epoch = row.live_epoch
                original_risk_epoch = row.risk_policy_epoch
                yield state
                state.validate()
                updated_json = _serialize_state(state)
                if state.execution_attestation_id is None:
                    raise PromotionStatePersistenceError(
                        "execution_attestation_required"
                    )
                control = _control_row(
                    session,
                    self._environment,
                    self._hashed_account,
                )
                if control is None:
                    raise PromotionStatePersistenceError(
                        "execution_control_required"
                    )
                if (
                    control.execution_attestation_id != original_attestation
                    or control.live_epoch != original_live_epoch
                    or control.risk_policy_epoch != original_risk_epoch
                ):
                    raise PromotionStatePersistenceError(
                        "promotion_execution_authority_changed"
                    )
                now = ensure_utc(self._clock())
                state_changed = updated_json != original_json
                pause_required = (
                    state.live_state is not PromotionLiveState.LATCHED
                    and state.reason_code == "step_up_locked"
                    and state.locked_until is not None
                )
                projection_changed = (
                    control.execution_attestation_id
                    != state.execution_attestation_id
                    or control.live_epoch != state.live_epoch
                    or control.risk_policy_epoch != state.risk_policy_epoch
                    or control.live_state
                    != (
                        "UNLOCKED"
                        if state.live_state is PromotionLiveState.UNLOCKED
                        else "LOCKED"
                    )
                    or (
                        state.live_state is PromotionLiveState.LATCHED
                        and control.state != "LATCHED_CRITICAL"
                    )
                    or (
                        pause_required
                        and control.state != "PAUSE_NEW_EXPOSURE"
                    )
                )
                if not state_changed and not projection_changed:
                    return
                if state_changed:
                    row.state_json = updated_json
                    row.live_state = state.live_state.value
                    row.execution_attestation_id = state.execution_attestation_id
                    row.live_epoch = state.live_epoch
                    row.risk_policy_epoch = state.risk_policy_epoch
                    row.version += 1
                    row.updated_at = now
                control.execution_attestation_id = state.execution_attestation_id
                control.live_epoch = state.live_epoch
                control.risk_policy_epoch = state.risk_policy_epoch
                control.live_state = (
                    "UNLOCKED"
                    if state.live_state is PromotionLiveState.UNLOCKED
                    else "LOCKED"
                )
                if state.live_state is PromotionLiveState.LATCHED:
                    control.state = "LATCHED_CRITICAL"
                    control.incident_epoch += 1
                elif pause_required:
                    if control.state == "LATCHED_CRITICAL":
                        raise PromotionStatePersistenceError(
                            "promotion_execution_latch_mismatch"
                        )
                    if control.state != "PAUSE_NEW_EXPOSURE":
                        control.state = "PAUSE_NEW_EXPOSURE"
                        control.incident_epoch += 1
                        _append_step_up_lockout_incident(
                            session,
                            control=control,
                            state=state,
                            occurred_at=(
                                state.failure_times[-1]
                                if state.failure_times
                                else now
                            ),
                        )
                control.reason = state.reason_code
                control.version += 1
                control.updated_at = now
        except PromotionStatePersistenceError:
            raise
        except SQLAlchemyError:
            raise PromotionStatePersistenceError(
                "promotion_state_repository_unavailable"
            ) from None


def _state_row(
    session: Session,
    environment: str,
    hashed_account: str,
) -> PromotionSecurityStateRow | None:
    return session.scalar(
        select(PromotionSecurityStateRow)
        .where(
            PromotionSecurityStateRow.environment == environment,
            PromotionSecurityStateRow.hashed_account == hashed_account,
        )
        .with_for_update()
    )


def _control_row(
    session: Session,
    environment: str,
    hashed_account: str,
) -> ExecutionControlRow | None:
    return session.scalar(
        select(ExecutionControlRow)
        .where(
            ExecutionControlRow.environment == environment,
            ExecutionControlRow.hashed_account == hashed_account,
        )
        .with_for_update()
    )


def _lock_account(
    session: Session,
    environment: str,
    hashed_account: str,
) -> None:
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        return
    material = f"{environment}\0{hashed_account}".encode()
    lock_key = int.from_bytes(
        hashlib.sha256(material).digest()[:8],
        "big",
        signed=True,
    )
    session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_key)"),
        {"lock_key": lock_key},
    )


def _append_step_up_lockout_incident(
    session: Session,
    *,
    control: ExecutionControlRow,
    state: PromotionSecurityState,
    occurred_at: datetime,
) -> None:
    if state.locked_until is None:
        raise PromotionStatePersistenceError("step_up_lockout_window_required")
    material = (
        "STEP_UP_LOCKOUT_V1|"
        f"{control.environment}|{control.hashed_account}|"
        f"{state.live_epoch}|{control.incident_epoch}|"
        f"{occurred_at.isoformat()}|{state.locked_until.isoformat()}"
    ).encode("ascii")
    correlation_ref = "sha256:" + hashlib.sha256(material).hexdigest()
    incident_id = str(
        uuid5(
            NAMESPACE_URL,
            f"money-pipe:execution-incident:{correlation_ref}",
        )
    )
    if session.get(ExecutionIncidentRow, incident_id) is None:
        session.add(
            ExecutionIncidentRow(
                incident_id=incident_id,
                execution_control_id=control.execution_control_id,
                correlation_ref=correlation_ref,
                reason="step_up_locked",
                state="OPEN",
                opened_at=occurred_at,
                resolved_at=None,
            )
        )


def _serialize_state(state: PromotionSecurityState) -> str:
    payload = {
        "challenge_sequence": state.challenge_sequence,
        "consumed_challenges": sorted(state.consumed_challenges),
        "consumed_time_steps": sorted(state.consumed_time_steps),
        "execution_artifacts_json": state.execution_artifacts_json,
        "execution_attestation_epoch": state.execution_attestation_epoch,
        "execution_attestation_id": state.execution_attestation_id,
        "failure_times": [value.isoformat() for value in state.failure_times],
        "issued_challenges": {
            key: {
                "challenge_hash": value.challenge_hash,
                "expires_at": value.expires_at.isoformat(),
                "issued_at": value.issued_at.isoformat(),
                "operation": value.operation,
                "target_hash": value.target_hash,
            }
            for key, value in sorted(state.issued_challenges.items())
        },
        "last_observed_at": _optional_time(state.last_observed_at),
        "live_epoch": state.live_epoch,
        "live_state": state.live_state.value,
        "locked_until": _optional_time(state.locked_until),
        "reason_code": state.reason_code,
        "risk_policy_epoch": state.risk_policy_epoch,
    }
    return json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )


def _deserialize_state(payload: str) -> PromotionSecurityState:
    try:
        value = json.loads(payload)
        issued = {
            key: StoredStepUpChallenge(
                challenge_hash=item["challenge_hash"],
                operation=item["operation"],
                target_hash=item["target_hash"],
                issued_at=_time(item["issued_at"]),
                expires_at=_time(item["expires_at"]),
            )
            for key, item in value["issued_challenges"].items()
        }
        state = PromotionSecurityState(
            live_state=PromotionLiveState(value["live_state"]),
            live_epoch=value["live_epoch"],
            risk_policy_epoch=value["risk_policy_epoch"],
            reason_code=value["reason_code"],
            execution_attestation_id=value["execution_attestation_id"],
            execution_artifacts_json=value["execution_artifacts_json"],
            execution_attestation_epoch=value["execution_attestation_epoch"],
            challenge_sequence=value["challenge_sequence"],
            consumed_challenges=set(value["consumed_challenges"]),
            consumed_time_steps=set(value["consumed_time_steps"]),
            failure_times=deque(
                _time(item) for item in value["failure_times"]
            ),
            issued_challenges=issued,
            locked_until=_optional_parsed_time(value["locked_until"]),
            last_observed_at=_optional_parsed_time(
                value["last_observed_at"]
            ),
        )
        state.validate()
        return state
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise PromotionStatePersistenceError(
            "invalid_promotion_state_payload"
        ) from None


def _time(value: str) -> datetime:
    return ensure_utc(datetime.fromisoformat(value))


def _optional_time(value: datetime | None) -> str | None:
    return None if value is None else ensure_utc(value).isoformat()


def _optional_parsed_time(value: str | None) -> datetime | None:
    return None if value is None else _time(value)
