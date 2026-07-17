"""Single-writer outbox dispatcher that commits uncertainty before external I/O."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from money_pipe.execution.outbox import (
    AuthorityEpochs,
    OutboxMessage,
    OutboxRepository,
    RepositoryUnavailableError,
    StaleClaimError,
)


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


class AuthorityProvider(Protocol):
    """Read current committed promotion authority immediately before send."""

    async def current(self) -> AuthorityEpochs: ...


class ExternalSender(Protocol):
    """The only port allowed to perform the external side effect."""

    async def send(self, message: OutboxMessage) -> SendResult: ...


class Dispatcher:
    """Poll, fence, commit UNKNOWN_IN_FLIGHT, send once, then acknowledge."""

    __slots__ = (
        "_authority",
        "_claim_lease",
        "_clock",
        "_owner_id",
        "_repository",
        "_request_ttl",
        "_sender",
    )

    def __init__(
        self,
        *,
        repository: OutboxRepository,
        authority: AuthorityProvider,
        sender: ExternalSender,
        owner_id: str,
        clock: Callable[[], datetime],
        claim_lease: timedelta = timedelta(seconds=30),
        request_ttl: timedelta = timedelta(seconds=30),
    ) -> None:
        self._repository = repository
        self._authority = authority
        self._sender = sender
        self._owner_id = owner_id
        self._clock = clock
        self._claim_lease = claim_lease
        self._request_ttl = request_ttl

    async def dispatch_once(self) -> DispatchOutcome:
        """Process one durable row without relying on an in-memory wake-up queue."""
        now = self._clock()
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

        try:
            result = await self._sender.send(prepared)
        except ConnectionError, OSError, TimeoutError:
            return DispatchOutcome.UNKNOWN_IN_FLIGHT

        try:
            await self._repository.acknowledge(claim, result, now=self._clock())
        except OSError, RepositoryUnavailableError, StaleClaimError:
            return DispatchOutcome.UNKNOWN_IN_FLIGHT
        return DispatchOutcome.ACKED
