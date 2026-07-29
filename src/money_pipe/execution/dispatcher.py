"""Single-writer outbox dispatcher that commits uncertainty before external I/O."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    require_order_authority,
)
from money_pipe.execution.gate_result import GateOrderDisposition, GateOrderResult
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    OutboxClaim,
    OutboxKind,
    OutboxMessage,
    OutboxRepository,
    RepositoryUnavailableError,
    StaleClaimError,
)
from money_pipe.execution.pre_send import PreSendDecision, PreSendReason


class DispatchOutcome(StrEnum):
    """One polling iteration outcome."""

    EMPTY = "EMPTY"
    ACKED = "ACKED"
    UNKNOWN_IN_FLIGHT = "UNKNOWN_IN_FLIGHT"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True, slots=True)
class SendResult:
    """Secret-free external reference returned by a sender."""

    external_reference: str
    gate_order_result: GateOrderResult | None = None


class AuthorityProvider(Protocol):
    """Read current committed promotion authority immediately before send."""

    async def current(self) -> AuthorityEpochs: ...


class ExternalSender(Protocol):
    """The only port allowed to perform the external side effect."""

    async def send(
        self,
        message: OutboxMessage,
        *,
        payload_fingerprint: str | None,
        capability: OrderAuthorityCapability,
    ) -> SendResult: ...

    async def reconcile(self, message: OutboxMessage) -> tuple[SendResult, ...]: ...


class PreSendGuard(Protocol):
    """Validate the durable manual envelope immediately before a Gate order."""

    async def check(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision: ...

    async def check_protection(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision: ...


class Dispatcher:
    """Poll, fence, commit UNKNOWN_IN_FLIGHT, send once, then acknowledge."""

    __slots__ = (
        "_authority",
        "_claim_lease",
        "_clock",
        "_owner_id",
        "_pre_send_guard",
        "_repository",
        "_request_ttl",
        "_sender",
    )

    def __init__(
        self,
        *,
        repository: OutboxRepository,
        authority: AuthorityProvider,
        pre_send_guard: PreSendGuard,
        sender: ExternalSender,
        owner_id: str,
        clock: Callable[[], datetime],
        claim_lease: timedelta = timedelta(seconds=30),
        request_ttl: timedelta = timedelta(seconds=30),
    ) -> None:
        self._repository = repository
        self._authority = authority
        self._pre_send_guard = pre_send_guard
        self._sender = sender
        self._owner_id = owner_id
        self._clock = clock
        self._claim_lease = claim_lease
        self._request_ttl = request_ttl

    async def dispatch_once(
        self,
        *,
        capability: OrderAuthorityCapability,
    ) -> DispatchOutcome:
        """Process one durable row without relying on an in-memory wake-up queue."""
        require_order_authority(capability)
        now = self._clock()
        try:
            recovery_claim = await self._repository.claim_unknown_in_flight(
                self._owner_id,
                now=now,
                lease=self._claim_lease,
            )
        except RepositoryUnavailableError:
            return DispatchOutcome.BLOCKED
        if recovery_claim is not None:
            return await self._reconcile_unknown(recovery_claim)

        try:
            claim = await self._repository.claim_next(
                self._owner_id,
                now=now,
                lease=self._claim_lease,
            )
        except RepositoryUnavailableError:
            return DispatchOutcome.BLOCKED
        if claim is None:
            return DispatchOutcome.EMPTY

        try:
            current_authority = await self._authority.current()
        except RepositoryUnavailableError:
            return DispatchOutcome.BLOCKED
        try:
            prepared = await self._repository.prepare_unknown_in_flight(
                claim,
                current_authority=current_authority,
                now=now,
                fixed_request_expiry=now + self._request_ttl,
            )
        except RepositoryUnavailableError, StaleClaimError:
            return DispatchOutcome.BLOCKED
        if prepared is None:
            return DispatchOutcome.BLOCKED

        payload_fingerprint: str | None = None
        expected_send_authority = prepared.authority
        authority_matches_prepared = True
        if prepared.kind is OutboxKind.GATE_ORDER:
            try:
                send_authority = await self._authority.current()
                guard = (
                    self._pre_send_guard.check
                    if prepared.exposure_increasing
                    else self._pre_send_guard.check_protection
                )
                decision: object = await guard(
                    payload_ref=prepared.payload_ref,
                    intent_id=prepared.intent_id,
                    authority=send_authority,
                )
            except Exception:
                return DispatchOutcome.UNKNOWN_IN_FLIGHT
            if not isinstance(decision, PreSendDecision):
                return DispatchOutcome.UNKNOWN_IN_FLIGHT
            if not decision.allowed:
                reason = f"pre_send_{decision.reason.value.lower()}"
                try:
                    await self._repository.poison_unknown_in_flight(
                        claim,
                        reason=reason,
                        now=self._clock(),
                    )
                except Exception:
                    return DispatchOutcome.UNKNOWN_IN_FLIGHT
                return DispatchOutcome.BLOCKED
            if decision.reason is not PreSendReason.ALLOWED or decision.fingerprint is None:
                return DispatchOutcome.UNKNOWN_IN_FLIGHT
            payload_fingerprint = decision.fingerprint

            if prepared.exposure_increasing:
                try:
                    expected_send_authority = await self._authority.current()
                except Exception:
                    return DispatchOutcome.UNKNOWN_IN_FLIGHT
                authority_matches_prepared = (
                    expected_send_authority == prepared.authority
                )

        post_started = False
        submission_unknown = False
        incident_fallback_required = False
        result: SendResult | None = None
        try:
            async with self._repository.hold_send_fence(
                claim,
                expected_authority=expected_send_authority,
                now=self._clock(),
                capability=capability,
            ) as fence:
                if fence is None:
                    return DispatchOutcome.BLOCKED
                if not authority_matches_prepared:
                    return DispatchOutcome.BLOCKED
                post_started = True
                try:
                    result = await self._sender.send(
                        fence.message,
                        payload_fingerprint=payload_fingerprint,
                        capability=capability,
                    )
                except (ConnectionError, OSError, TimeoutError):
                    submission_unknown = True
                    try:
                        await fence.mark_submission_unknown(
                            reason="gate_submission_unknown",
                            occurred_at=self._clock(),
                        )
                    except Exception:
                        incident_fallback_required = True
        except Exception:
            if not post_started:
                return DispatchOutcome.BLOCKED
            submission_unknown = True
            incident_fallback_required = True

        if submission_unknown:
            if incident_fallback_required:
                try:
                    await self._repository.record_submission_unknown(
                        claim,
                        reason="gate_submission_unknown",
                        occurred_at=self._clock(),
                        capability=capability,
                    )
                except Exception:
                    pass
            return DispatchOutcome.UNKNOWN_IN_FLIGHT
        if result is None:
            return DispatchOutcome.UNKNOWN_IN_FLIGHT

        rejected = (
            prepared.kind is OutboxKind.GATE_ORDER
            and _is_definitive_rejection(result)
        )
        try:
            if rejected:
                await self._repository.reject_definitively(
                    claim,
                    result,
                    now=self._clock(),
                )
            else:
                await self._repository.acknowledge(claim, result, now=self._clock())
        except OSError, RepositoryUnavailableError, StaleClaimError:
            return DispatchOutcome.UNKNOWN_IN_FLIGHT
        return DispatchOutcome.BLOCKED if rejected else DispatchOutcome.ACKED

    async def _reconcile_unknown(self, claim: OutboxClaim) -> DispatchOutcome:
        """Resolve one expired unknown exclusively through read-only venue lookups."""
        try:
            message = await self._repository.get(claim.outbox_id)
            if (
                message.kind not in {
                    OutboxKind.GATE_ORDER,
                    OutboxKind.GATE_CANCEL,
                }
                or message.claim_owner != claim.claim_owner
                or message.fencing_token != claim.fencing_token
            ):
                return DispatchOutcome.UNKNOWN_IN_FLIGHT
            matches: object = await self._sender.reconcile(message)
        except Exception:
            return DispatchOutcome.UNKNOWN_IN_FLIGHT
        if (
            not isinstance(matches, tuple)
            or len(matches) != 1
            or not isinstance(matches[0], SendResult)
        ):
            return DispatchOutcome.UNKNOWN_IN_FLIGHT
        result = matches[0]
        rejected = (
            message.kind is OutboxKind.GATE_ORDER
            and _is_definitive_rejection(result)
        )
        try:
            if rejected:
                await self._repository.reject_definitively(
                    claim,
                    result,
                    now=self._clock(),
                )
            else:
                await self._repository.acknowledge(
                    claim,
                    result,
                    now=self._clock(),
                )
        except Exception:
            return DispatchOutcome.UNKNOWN_IN_FLIGHT
        return DispatchOutcome.BLOCKED if rejected else DispatchOutcome.ACKED


def _is_definitive_rejection(result: SendResult) -> bool:
    evidence = result.gate_order_result
    return evidence is not None and evidence.disposition is GateOrderDisposition.REJECTED
