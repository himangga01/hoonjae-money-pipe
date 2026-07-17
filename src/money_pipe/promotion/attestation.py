"""Immutable execution artifact tuples and atomic live-epoch transitions."""

import hashlib
import json
from dataclasses import asdict, dataclass

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.promotion.live_lock import LiveLock
from money_pipe.promotion.state import PromotionSecurityState, relock_promotion_state


@dataclass(frozen=True, slots=True)
class ExecutionArtifactTuple:
    """The six artifact/account values to which execution evidence is bound."""

    build_hash: str
    gate_adapter_contract_version: str
    db_schema_revision: str
    risk_policy_hash: str
    environment: str
    hashed_subaccount: str

    def __post_init__(self) -> None:
        for reference in (self.build_hash, self.risk_policy_hash, self.hashed_subaccount):
            if not is_canonical_sha256_reference(reference):
                raise ValueError("canonical_sha256_reference_required")


@dataclass(frozen=True, slots=True)
class ExecutionAttestation:
    """Content-addressed tuple bound to the current live epoch."""

    attestation_id: str
    artifacts: ExecutionArtifactTuple
    live_epoch: int


@dataclass(frozen=True, slots=True)
class AttestationDecision:
    """Result of comparing observed artifacts with the current tuple."""

    attestation: ExecutionAttestation
    changed: bool


def _canonical_artifacts_json(artifacts: ExecutionArtifactTuple) -> str:
    return json.dumps(
        asdict(artifacts),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )


def _attestation_id(canonical_artifacts_json: str) -> str:
    digest = hashlib.sha256(canonical_artifacts_json.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _artifacts_from_json(canonical_artifacts_json: str) -> ExecutionArtifactTuple:
    payload: object = json.loads(canonical_artifacts_json)
    if not isinstance(payload, dict):
        raise ValueError("invalid_persisted_attestation")

    def required_string(key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, str):
            raise ValueError("invalid_persisted_attestation")
        return value

    return ExecutionArtifactTuple(
        build_hash=required_string("build_hash"),
        gate_adapter_contract_version=required_string("gate_adapter_contract_version"),
        db_schema_revision=required_string("db_schema_revision"),
        risk_policy_hash=required_string("risk_policy_hash"),
        environment=required_string("environment"),
        hashed_subaccount=required_string("hashed_subaccount"),
    )


def _current_attestation(state: PromotionSecurityState) -> ExecutionAttestation | None:
    if (
        state.execution_attestation_id is None
        or state.execution_artifacts_json is None
        or state.execution_attestation_epoch is None
    ):
        return None
    return ExecutionAttestation(
        attestation_id=state.execution_attestation_id,
        artifacts=_artifacts_from_json(state.execution_artifacts_json),
        live_epoch=state.execution_attestation_epoch,
    )


class AttestationTracker:
    """Compare and bind tuples inside the same transaction as durable relocking."""

    __slots__ = ("_live_lock",)

    def __init__(self, live_lock: LiveLock) -> None:
        self._live_lock = live_lock

    @property
    def current(self) -> ExecutionAttestation | None:
        with self._live_lock._transaction() as state:
            return _current_attestation(state)

    def observe(self, artifacts: ExecutionArtifactTuple) -> AttestationDecision:
        """Serialize tuple comparison, epoch increment, relock, and binding."""
        canonical_json = _canonical_artifacts_json(artifacts)
        attestation_id = _attestation_id(canonical_json)

        with self._live_lock._transaction() as state:
            current = _current_attestation(state)
            changed = current is not None and state.execution_artifacts_json != canonical_json
            if changed:
                relock_promotion_state(state, "execution_attestation_changed")

            if current is None or changed or current.live_epoch != state.live_epoch:
                current = ExecutionAttestation(
                    attestation_id=attestation_id,
                    artifacts=artifacts,
                    live_epoch=state.live_epoch,
                )
                state.execution_attestation_id = attestation_id
                state.execution_artifacts_json = canonical_json
                state.execution_attestation_epoch = state.live_epoch

            return AttestationDecision(attestation=current, changed=changed)
