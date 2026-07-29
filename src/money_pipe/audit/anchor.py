"""Synchronous off-host WORM anchoring before zero-loss state changes."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final, Protocol, Self

from money_pipe.audit.chain import AuditChain, TombstoneCatalog
from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc

WORM_ANCHOR_SCHEMA = "WORM_AUDIT_ANCHOR_V1"
_ANCHOR_PERMIT_SEAL: Final = object()


class WormAnchorError(SafeDomainError):
    """A WORM confirmation is missing, stale, or unavailable."""


class AnchorAction(StrEnum):
    """State changes that require a zero-loss off-host anchor first."""

    LIVE_EXTERNAL_CHANGE = "LIVE_EXTERNAL_CHANGE"
    TTL_PAYLOAD_DELETE = "TTL_PAYLOAD_DELETE"


@dataclass(frozen=True, slots=True)
class WormAnchor:
    """Immutable heads and purpose synchronously written to off-host WORM."""

    schema: str
    sequence: int
    action: AnchorAction
    audit_head: str
    tombstone_catalog_hash: str
    confirmed_at: datetime
    anchor_hash: str


@dataclass(frozen=True, slots=True, init=False)
class AnchorPermit:
    """Single-use binding between one confirmation and current local heads."""

    action: AnchorAction
    audit_head: str
    tombstone_catalog_hash: str
    confirmation_ref: str
    _issuer_seal: object | None = field(default=None, repr=False, compare=False)

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        del args, kwargs
        raise WormAnchorError("anchor_permit_factory_required")

    @classmethod
    def _mint(
        cls,
        *,
        seal: object,
        issuer_seal: object,
        action: AnchorAction,
        audit_head: str,
        tombstone_catalog_hash: str,
        confirmation_ref: str,
    ) -> Self:
        if seal is not _ANCHOR_PERMIT_SEAL:
            raise WormAnchorError("anchor_permit_factory_required")
        permit = object.__new__(cls)
        for name, value in (
            ("action", action),
            ("audit_head", audit_head),
            ("tombstone_catalog_hash", tombstone_catalog_hash),
            ("confirmation_ref", confirmation_ref),
            ("_issuer_seal", issuer_seal),
        ):
            object.__setattr__(permit, name, value)
        return permit


class WormPort(Protocol):
    """Off-host append-only confirmation boundary."""

    def confirm(self, anchor: WormAnchor) -> str: ...


class InMemoryWormPort:
    """Deterministic append-only WORM reference adapter used by local evidence."""

    __slots__ = ("_confirmations",)

    def __init__(self) -> None:
        self._confirmations: list[WormAnchor] = []

    @property
    def confirmations(self) -> tuple[WormAnchor, ...]:
        return tuple(self._confirmations)

    def confirm(self, anchor: WormAnchor) -> str:
        if not isinstance(anchor, WormAnchor):
            raise WormAnchorError("worm_anchor_required")
        if self._confirmations and anchor.sequence != self._confirmations[-1].sequence + 1:
            raise WormAnchorError("worm_anchor_sequence_mismatch")
        if not self._confirmations and anchor.sequence != 1:
            raise WormAnchorError("worm_anchor_sequence_mismatch")
        self._confirmations.append(anchor)
        return anchor.anchor_hash


class AnchorCoordinator:
    """Create, synchronously confirm, and consume current-head permits."""

    __slots__ = (
        "_chain",
        "_consumed",
        "_issuer_seal",
        "_sequence",
        "_tombstones",
        "_worm",
    )

    def __init__(
        self,
        *,
        chain: AuditChain,
        tombstones: TombstoneCatalog,
        worm: WormPort,
    ) -> None:
        if not isinstance(chain, AuditChain) or not isinstance(tombstones, TombstoneCatalog):
            raise WormAnchorError("audit_heads_required")
        self._chain = chain
        self._tombstones = tombstones
        self._worm = worm
        self._issuer_seal = object()
        self._sequence = 0
        self._consumed: set[str] = set()

    def confirm_before(
        self,
        action: AnchorAction,
        *,
        confirmed_at: datetime,
    ) -> AnchorPermit:
        if not isinstance(action, AnchorAction):
            raise WormAnchorError("anchor_action_required")
        try:
            timestamp = ensure_utc(confirmed_at)
        except (TypeError, ValueError):
            raise WormAnchorError("utc_anchor_time_required") from None
        sequence = self._sequence + 1
        anchor_hash = _anchor_hash(
            sequence=sequence,
            action=action,
            audit_head=self._chain.head,
            tombstone_head=self._tombstones.head,
            confirmed_at=timestamp,
        )
        anchor = WormAnchor(
            schema=WORM_ANCHOR_SCHEMA,
            sequence=sequence,
            action=action,
            audit_head=self._chain.head,
            tombstone_catalog_hash=self._tombstones.head,
            confirmed_at=timestamp,
            anchor_hash=anchor_hash,
        )
        confirmation_ref = self._worm.confirm(anchor)
        if (
            not is_canonical_sha256_reference(confirmation_ref)
            or confirmation_ref != anchor_hash
        ):
            raise WormAnchorError("worm_confirmation_mismatch")
        self._sequence = sequence
        return AnchorPermit._mint(
            seal=_ANCHOR_PERMIT_SEAL,
            issuer_seal=self._issuer_seal,
            action=action,
            audit_head=anchor.audit_head,
            tombstone_catalog_hash=anchor.tombstone_catalog_hash,
            confirmation_ref=confirmation_ref,
        )

    def require_current(self, permit: AnchorPermit, action: AnchorAction) -> None:
        """Consume one permit only while both local heads remain exactly anchored."""
        if type(permit) is not AnchorPermit or permit.action is not action:
            raise WormAnchorError("anchor_permit_action_mismatch")
        if getattr(permit, "_issuer_seal", None) is not self._issuer_seal:
            raise WormAnchorError("anchor_permit_issuer_mismatch")
        if permit.confirmation_ref in self._consumed:
            raise WormAnchorError("anchor_permit_replayed")
        if (
            permit.audit_head != self._chain.head
            or permit.tombstone_catalog_hash != self._tombstones.head
        ):
            raise WormAnchorError("anchor_permit_stale")
        self._consumed.add(permit.confirmation_ref)


def _anchor_hash(
    *,
    sequence: int,
    action: AnchorAction,
    audit_head: str,
    tombstone_head: str,
    confirmed_at: datetime,
) -> str:
    canonical = json.dumps(
        (
            WORM_ANCHOR_SCHEMA,
            sequence,
            action.value,
            audit_head,
            tombstone_head,
            confirmed_at.isoformat(),
        ),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("ascii")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()
