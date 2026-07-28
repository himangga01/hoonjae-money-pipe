"""Failure injection at commit, claim, send, and ack boundaries."""

from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    _mint_order_authority,
    require_order_authority,
)
from money_pipe.execution.dispatcher import Dispatcher, DispatchOutcome, SendResult
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    InMemoryOutboxRepository,
    OutboxClaim,
    OutboxKind,
    OutboxMessage,
    OutboxState,
)
from money_pipe.execution.pre_send import PreSendDecision, PreSendReason

T0 = datetime(2026, 7, 17, tzinfo=UTC)
AUTHORITY = AuthorityEpochs("sha256:" + "c" * 64, 3, 5)
ORDER_CAPABILITY = _mint_order_authority()
PAYLOAD_FINGERPRINT = "sha256:" + "d" * 64


def message(sequence: int) -> OutboxMessage:
    return OutboxMessage.pending(
        outbox_id=f"018f1e2d-3c4b-7a69-9a01-{sequence:012d}",
        intent_id=f"018f1e2d-3c4b-7a69-9a02-{sequence:012d}",
        idempotency_key=f"logical:chaos-{sequence}",
        kind=OutboxKind.GATE_ORDER,
        payload_ref=f"payload:018f1e2d-3c4b-7a69-9a03-{sequence:012d}",
        exposure_increasing=True,
        authority=AUTHORITY,
        created_at=T0,
        next_retry_at=T0,
    )


class AuthorityProvider:
    async def current(self) -> AuthorityEpochs:
        return AUTHORITY


class PreSendGuard:
    async def check(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision:
        del payload_ref, intent_id
        assert authority == AUTHORITY
        return PreSendDecision(
            True,
            PreSendReason.ALLOWED,
            PAYLOAD_FINGERPRINT,
            T0,
        )


class CountingSender:
    def __init__(self) -> None:
        self.calls: dict[str, int] = {}
        self.reconcile_calls: dict[str, int] = {}

    async def send(
        self,
        outbox: OutboxMessage,
        *,
        payload_fingerprint: str | None,
        capability: OrderAuthorityCapability,
    ) -> SendResult:
        require_order_authority(capability)
        assert payload_fingerprint == PAYLOAD_FINGERPRINT
        self.calls[outbox.idempotency_key] = self.calls.get(outbox.idempotency_key, 0) + 1
        return SendResult(external_reference="gate-order:masked")

    async def reconcile(self, outbox: OutboxMessage) -> tuple[SendResult, ...]:
        self.reconcile_calls[outbox.idempotency_key] = (
            self.reconcile_calls.get(outbox.idempotency_key, 0) + 1
        )
        return (SendResult(external_reference="gate-order:reconciled"),)


class AckFailingRepository(InMemoryOutboxRepository):
    def __init__(self, messages: tuple[OutboxMessage, ...]) -> None:
        super().__init__(messages)
        self.remaining_failures = 1

    async def acknowledge(
        self,
        claim: OutboxClaim,
        result: SendResult,
        *,
        now: datetime,
    ) -> None:
        if self.remaining_failures:
            self.remaining_failures -= 1
            raise OSError("db_unavailable")
        await super().acknowledge(claim, result, now=now)


@pytest.mark.chaos
async def test_send_ack_crash_leaves_unknown_and_restart_never_duplicates() -> None:
    repository = AckFailingRepository((message(1),))
    sender = CountingSender()
    dispatcher = Dispatcher(
        repository=repository,
        authority=AuthorityProvider(),
        pre_send_guard=PreSendGuard(),
        sender=sender,
        owner_id="worker-a",
        clock=lambda: T0,
    )

    assert (
        await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)
        is DispatchOutcome.UNKNOWN_IN_FLIGHT
    )
    restarted = Dispatcher(
        repository=repository,
        authority=AuthorityProvider(),
        pre_send_guard=PreSendGuard(),
        sender=sender,
        owner_id="worker-b",
        clock=lambda: T0 + timedelta(seconds=31),
    )
    assert await restarted.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.ACKED
    assert sender.calls[message(1).idempotency_key] == 1
    assert sender.reconcile_calls[message(1).idempotency_key] == 1
    assert (await repository.get(message(1).outbox_id)).state is OutboxState.ACKED


@pytest.mark.chaos
async def test_stale_owner_resume_after_takeover_produces_zero_send() -> None:
    repository = InMemoryOutboxRepository([message(2)])
    stale = await repository.claim_next("stale", now=T0, lease=timedelta(seconds=1))
    assert stale is not None
    fresh = await repository.claim_next(
        "fresh", now=T0 + timedelta(seconds=2), lease=timedelta(seconds=10)
    )
    assert fresh is not None

    prepared_stale = await repository.try_prepare_unknown_in_flight(
        stale,
        current_authority=AUTHORITY,
        now=T0 + timedelta(seconds=2),
        fixed_request_expiry=T0 + timedelta(seconds=30),
    )
    prepared_fresh = await repository.try_prepare_unknown_in_flight(
        fresh,
        current_authority=AUTHORITY,
        now=T0 + timedelta(seconds=2),
        fixed_request_expiry=T0 + timedelta(seconds=30),
    )

    assert prepared_stale is None
    assert prepared_fresh is not None


@pytest.mark.chaos
async def test_ten_thousand_restart_replays_never_send_unknown_or_acked_message_twice() -> None:
    sender = CountingSender()
    for sequence in range(1, 10_001):
        repository = InMemoryOutboxRepository([message(sequence)])
        dispatcher = Dispatcher(
            repository=repository,
            authority=AuthorityProvider(),
            pre_send_guard=PreSendGuard(),
            sender=sender,
            owner_id="worker-a",
            clock=lambda: T0,
        )
        outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)
        assert outcome is DispatchOutcome.ACKED
        assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.EMPTY

    assert len(sender.calls) == 10_000
    assert max(sender.calls.values()) == 1
