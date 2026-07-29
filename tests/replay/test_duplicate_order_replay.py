"""10,000회 update/callback/timeout/restart/DB/stale-owner 중복 주문 재생."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.control.telegram.models import TelegramUpdate, TelegramUpdateKind
from money_pipe.control.telegram.poller import InMemoryTelegramUpdateLedger
from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    _mint_order_authority,
    require_order_authority,
)
from money_pipe.execution.dispatcher import Dispatcher, DispatchOutcome, SendResult
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    InMemoryOutboxRepository,
    OutboxKind,
    OutboxMessage,
    OutboxState,
    RepositoryUnavailableError,
)
from money_pipe.execution.pre_send import PreSendDecision, PreSendReason

pytestmark = pytest.mark.replay

T0 = datetime(2026, 7, 29, 6, 0, tzinfo=UTC)
AUTHORITY = AuthorityEpochs("sha256:" + "a" * 64, 7, 11)
PAYLOAD_FINGERPRINT = "sha256:" + "b" * 64
CAPABILITY = _mint_order_authority()
REPLAY_COUNT = 10_000
LEDGER_PEPPER = hashlib.sha256(b"telegram-ledger-replay-fixture").digest()


def _message(sequence: int) -> OutboxMessage:
    return OutboxMessage.pending(
        outbox_id=f"018f1e2d-3c4b-7a69-aa01-{sequence:012d}",
        intent_id=f"018f1e2d-3c4b-7a69-aa02-{sequence:012d}",
        idempotency_key=f"replay:logical-{sequence}",
        kind=OutboxKind.GATE_ORDER,
        payload_ref=f"payload:018f1e2d-3c4b-7a69-aa03-{sequence:012d}",
        exposure_increasing=True,
        authority=AUTHORITY,
        created_at=T0,
        next_retry_at=T0,
    )


class ReplayClock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


class StaticAuthority:
    async def current(self) -> AuthorityEpochs:
        return AUTHORITY


class StaticPreSendGuard:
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
            allowed=True,
            reason=PreSendReason.ALLOWED,
            fingerprint=PAYLOAD_FINGERPRINT,
            checked_at=T0,
        )


class CountingVenue:
    """Count POST starts; reconciliation is read-only and never increments it."""

    def __init__(self) -> None:
        self.sends: dict[str, int] = {}
        self.timeout_once: set[str] = set()
        self.timed_out: set[str] = set()
        self.unintended_duplicates = 0

    async def send(
        self,
        message: OutboxMessage,
        *,
        payload_fingerprint: str | None,
        capability: OrderAuthorityCapability,
    ) -> SendResult:
        require_order_authority(capability)
        assert payload_fingerprint == PAYLOAD_FINGERPRINT
        count = self.sends.get(message.idempotency_key, 0) + 1
        self.sends[message.idempotency_key] = count
        if count > 1:
            self.unintended_duplicates += 1
        if (
            message.idempotency_key in self.timeout_once
            and message.idempotency_key not in self.timed_out
        ):
            self.timed_out.add(message.idempotency_key)
            raise TimeoutError("synthetic_unknown_submission")
        return SendResult(external_reference="gate-order:<opaque>")

    async def reconcile(self, message: OutboxMessage) -> tuple[SendResult, ...]:
        assert message.idempotency_key in self.sends
        return (SendResult(external_reference="gate-order:<reconciled>"),)


class OneClaimPartitionRepository(InMemoryOutboxRepository):
    """Fail one primary claim read, then recover with the same durable row."""

    def __init__(self, message: OutboxMessage) -> None:
        super().__init__((message,))
        self.partitioned = True

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ):
        if self.partitioned:
            self.partitioned = False
            raise RepositoryUnavailableError("repository_unavailable")
        return await super().claim_next(owner, now=now, lease=lease)


def _dispatcher(
    repository: InMemoryOutboxRepository,
    venue: CountingVenue,
    clock: ReplayClock,
    *,
    owner: str,
) -> Dispatcher:
    return Dispatcher(
        repository=repository,
        authority=StaticAuthority(),
        pre_send_guard=StaticPreSendGuard(),
        sender=venue,
        owner_id=owner,
        clock=clock,
    )


async def _dispatch_normal(
    repository: InMemoryOutboxRepository,
    venue: CountingVenue,
    clock: ReplayClock,
    *,
    owner: str,
) -> None:
    outcome = await _dispatcher(
        repository,
        venue,
        clock,
        owner=owner,
    ).dispatch_once(capability=CAPABILITY)
    assert outcome is DispatchOutcome.ACKED


async def test_ten_thousand_deterministic_fault_replays_have_zero_duplicate_external_send() -> None:
    venue = CountingVenue()
    unresolved = 0

    for sequence in range(1, REPLAY_COUNT + 1):
        fault = sequence % 6
        message = _message(sequence)
        repository: InMemoryOutboxRepository
        clock = ReplayClock()

        if fault in {0, 1}:
            repository = InMemoryOutboxRepository()
            ledger = InMemoryTelegramUpdateLedger(
                receipt_pepper=LEDGER_PEPPER,
                receipt_key_version="test-v1",
            )

            async def persist_once(
                current: OutboxMessage = message,
                current_repository: InMemoryOutboxRepository = repository,
            ) -> None:
                await current_repository.enqueue(current, capability=CAPABILITY)

            if fault == 0:
                update = TelegramUpdate(
                    update_id=sequence * 2,
                    kind=TelegramUpdateKind.MESSAGE,
                    user_id=101,
                    chat_id=202,
                    chat_type="private",
                    text="/status",
                    received_at=T0,
                )
                await ledger.commit(update, persist_once)
                await ledger.commit(update, persist_once)
            else:
                callback_ref = f"opaque-callback-{sequence}"
                first = TelegramUpdate(
                    update_id=sequence * 2,
                    kind=TelegramUpdateKind.CALLBACK_QUERY,
                    user_id=101,
                    chat_id=202,
                    chat_type="private",
                    callback_query_id=callback_ref,
                    callback_data="confirm:<opaque>",
                    received_at=T0,
                )
                replay = TelegramUpdate(
                    update_id=sequence * 2 + 1,
                    kind=TelegramUpdateKind.CALLBACK_QUERY,
                    user_id=101,
                    chat_id=202,
                    chat_type="private",
                    callback_query_id=callback_ref,
                    callback_data="confirm:<opaque>",
                    received_at=T0,
                )
                await ledger.commit(first, persist_once)
                await ledger.commit(replay, persist_once)
            await _dispatch_normal(
                repository,
                venue,
                clock,
                owner="worker-ingress",
            )
        elif fault == 2:
            repository = InMemoryOutboxRepository((message,))
            venue.timeout_once.add(message.idempotency_key)
            first = await _dispatcher(
                repository,
                venue,
                clock,
                owner="worker-timeout",
            ).dispatch_once(capability=CAPABILITY)
            assert first is DispatchOutcome.UNKNOWN_IN_FLIGHT
            clock.now = T0 + timedelta(seconds=31)
            recovered = await _dispatcher(
                repository,
                venue,
                clock,
                owner="worker-reconcile",
            ).dispatch_once(capability=CAPABILITY)
            assert recovered is DispatchOutcome.ACKED
        elif fault == 3:
            repository = InMemoryOutboxRepository((message,))
            await _dispatch_normal(
                repository,
                venue,
                clock,
                owner="worker-before-restart",
            )
            restarted = await _dispatcher(
                repository,
                venue,
                clock,
                owner="worker-after-restart",
            ).dispatch_once(capability=CAPABILITY)
            assert restarted is DispatchOutcome.EMPTY
        elif fault == 4:
            repository = OneClaimPartitionRepository(message)
            blocked = await _dispatcher(
                repository,
                venue,
                clock,
                owner="worker-partitioned",
            ).dispatch_once(capability=CAPABILITY)
            assert blocked is DispatchOutcome.BLOCKED
            await _dispatch_normal(
                repository,
                venue,
                clock,
                owner="worker-recovered",
            )
        else:
            repository = InMemoryOutboxRepository((message,))
            stale = await repository.claim_next(
                "worker-stale",
                now=T0,
                lease=timedelta(seconds=1),
            )
            assert stale is not None
            fresh = await repository.claim_next(
                "worker-fresh",
                now=T0 + timedelta(seconds=2),
                lease=timedelta(seconds=30),
            )
            assert fresh is not None
            stale_prepared = await repository.try_prepare_unknown_in_flight(
                stale,
                current_authority=AUTHORITY,
                now=T0 + timedelta(seconds=2),
                fixed_request_expiry=T0 + timedelta(seconds=30),
            )
            assert stale_prepared is None
            prepared = await repository.prepare_unknown_in_flight(
                fresh,
                current_authority=AUTHORITY,
                now=T0 + timedelta(seconds=2),
                fixed_request_expiry=T0 + timedelta(seconds=30),
            )
            assert prepared is not None
            async with repository.hold_send_fence(
                fresh,
                expected_authority=AUTHORITY,
                now=T0 + timedelta(seconds=2),
                capability=CAPABILITY,
            ) as fence:
                assert fence is not None
                result = await venue.send(
                    fence.message,
                    payload_fingerprint=PAYLOAD_FINGERPRINT,
                    capability=CAPABILITY,
                )
            await repository.acknowledge(
                fresh,
                result,
                now=T0 + timedelta(seconds=3),
            )

        if (await repository.get(message.outbox_id)).state is not OutboxState.ACKED:
            unresolved += 1

    assert len(venue.sends) == REPLAY_COUNT
    assert sum(venue.sends.values()) == REPLAY_COUNT
    assert venue.unintended_duplicates == 0
    assert unresolved == 0
