"""Immutable execution artifact tuples and live-epoch transitions."""

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Protocol

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.promotion.live_lock import LiveLock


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


class AttestationStateStore(Protocol):
    """Durable port for the current immutable execution attestation."""

    def load_current(self) -> ExecutionAttestation | None:
        """Load the tuple bound before this process instance started."""
        ...

    def save_current(self, attestation: ExecutionAttestation) -> None:
        """Persist the current tuple and epoch before promotion continues."""
        ...


class InMemoryAttestationStateStore:
    """Deterministic shared state-store adapter for unit tests."""

    __slots__ = ("_current",)

    def __init__(self) -> None:
        self._current: ExecutionAttestation | None = None

    def load_current(self) -> ExecutionAttestation | None:
        return self._current

    def save_current(self, attestation: ExecutionAttestation) -> None:
        self._current = attestation


def _attestation_id(artifacts: ExecutionArtifactTuple) -> str:
    canonical = json.dumps(
        asdict(artifacts),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


class AttestationTracker:
    """Compare artifact tuples and relock before accepting a changed tuple."""

    __slots__ = ("_live_lock", "_state_store")

    def __init__(self, live_lock: LiveLock, state_store: AttestationStateStore) -> None:
        self._live_lock = live_lock
        self._state_store = state_store

    @property
    def current(self) -> ExecutionAttestation | None:
        return self._state_store.load_current()

    def observe(self, artifacts: ExecutionArtifactTuple) -> AttestationDecision:
        """Bind the initial tuple or increment and relock when content changes."""
        current = self._state_store.load_current()
        if current is not None and self._live_lock.live_epoch < current.live_epoch:
            raise ValueError("stale_live_epoch_projection")
        changed = current is not None and current.artifacts != artifacts
        if changed:
            self._live_lock.relock("execution_attestation_changed")

        if current is None or changed or current.live_epoch != self._live_lock.live_epoch:
            current = ExecutionAttestation(
                attestation_id=_attestation_id(artifacts),
                artifacts=artifacts,
                live_epoch=self._live_lock.live_epoch,
            )
            self._state_store.save_current(current)

        self._live_lock.bind_attestation(current.attestation_id)
        return AttestationDecision(attestation=current, changed=changed)
