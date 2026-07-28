"""Common causal audit emitter over the append-only reference chain."""

from datetime import datetime

from money_pipe.audit.chain import AuditChain
from money_pipe.audit.models import AuditEvent, AuditEventDraft
from money_pipe.domain.errors import SafeDomainError


class CausalAuditError(SafeDomainError):
    """A causal event references an unknown or cyclic audit parent."""


class CausalAuditEmitter:
    """Append validated reference-only events and reconstruct their causal path."""

    __slots__ = ("_chain",)

    def __init__(self, chain: AuditChain) -> None:
        if not isinstance(chain, AuditChain):
            raise CausalAuditError("audit_chain_required")
        self._chain = chain

    @property
    def chain(self) -> AuditChain:
        return self._chain

    def emit(
        self,
        *,
        event_type: str,
        entity_ref: str,
        redacted_payload_ref: str | None,
        source_hash: str | None,
        causal_parent_refs: tuple[str, ...],
        evidence_refs: tuple[str, ...],
        occurred_at: datetime,
        recorded_at: datetime,
    ) -> AuditEvent:
        """Append only after every causal parent is already durable in this chain."""
        by_hash = {event.event_hash: event for event in self._chain.events}
        if any(parent not in by_hash for parent in causal_parent_refs):
            raise CausalAuditError("causal_parent_not_found")
        draft = AuditEventDraft(
            event_type=event_type,
            entity_ref=entity_ref,
            redacted_payload_ref=redacted_payload_ref,
            source_hash=source_hash,
            causal_parent_refs=causal_parent_refs,
            evidence_refs=evidence_refs,
            occurred_at=occurred_at,
        )
        return self._chain.append(draft, recorded_at=recorded_at)

    def replay_causal_path(self, tip_hash: str) -> tuple[AuditEvent, ...]:
        """Return parents-before-children causal evidence for one event tip."""
        by_hash = {event.event_hash: event for event in self._chain.events}
        if tip_hash not in by_hash:
            raise CausalAuditError("causal_tip_not_found")
        ordered: list[AuditEvent] = []
        visited: set[str] = set()
        active: set[str] = set()

        def visit(event_hash: str) -> None:
            if event_hash in visited:
                return
            if event_hash in active:
                raise CausalAuditError("causal_cycle_detected")
            event = by_hash.get(event_hash)
            if event is None:
                raise CausalAuditError("causal_parent_not_found")
            active.add(event_hash)
            for parent in event.causal_parent_refs:
                visit(parent)
            active.remove(event_hash)
            visited.add(event_hash)
            ordered.append(event)

        visit(tip_hash)
        return tuple(ordered)
