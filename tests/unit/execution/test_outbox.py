"""Transactional outbox claim, fencing, and pre-send authority tests."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from money_pipe.execution.dispatcher import Dispatcher, DispatchOutcome, SendResult
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    InMemoryOutboxRepository,
    OutboxKind,
    OutboxMessage,
    OutboxState,
    RepositoryUnavailableError,
    StaleClaimError,
)
from money_pipe.persistence.repository import (
    OrderIntentRecord,
    PersistenceContractError,
    validate_intent_outbox_pair,
)

T0 = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
AUTHORITY = AuthorityEpochs(
    execution_attestation_id="sha256:" + "a" * 64,
    live_epoch=7,
    risk_policy_epoch=11,
)


def pending_message(*, suffix: int = 1) -> OutboxMessage:
    return OutboxMessage.pending(
        outbox_id=f"018f1e2d-3c4b-7a69-8f01-{suffix:012d}",
        intent_id=f"018f1e2d-3c4b-7a69-8f02-{suffix:012d}",
        idempotency_key=f"logical:t-h1{'a' * 24}{suffix:02d}",
        kind=OutboxKind.GATE_ORDER,
        payload_ref=f"payload:018f1e2d-3c4b-7a69-8f03-{suffix:012d}",
        exposure_increasing=True,
        authority=AUTHORITY,
        created_at=T0,
        next_retry_at=T0,
    )


def intent_record(*, source_type: str = "MANUAL") -> OrderIntentRecord:
    return OrderIntentRecord(
        intent_id=pending_message().intent_id,
        correlation_id="018f1e2d-3c4b-7a69-8f04-000000000001",
        source_type=source_type,
        environment="TESTNET",
        hashed_account="sha256:" + "b" * 64,
        market_type="SPOT",
        symbol="BTC_USDT",
        base_asset="BTC",
        direction="LONG",
        budget_usdt="100.00",
        planned_loss="1.00",
        risk_policy_id="018f1e2d-3c4b-7a69-8f05-000000000001",
        execution_attestation_id=AUTHORITY.execution_attestation_id,
        live_epoch=AUTHORITY.live_epoch,
        risk_policy_epoch=AUTHORITY.risk_policy_epoch,
        created_at=T0,
    )


class StaticAuthority:
    def __init__(self, authority: AuthorityEpochs) -> None:
        self.authority = authority

    async def current(self) -> AuthorityEpochs:
        return self.authority


class UnavailableAuthority:
    async def current(self) -> AuthorityEpochs:
        raise RepositoryUnavailableError("repository_unavailable")


class RecordingSender:
    def __init__(self, repository: InMemoryOutboxRepository, *, fail: bool = False) -> None:
        self.repository = repository
        self.fail = fail
        self.calls = 0
        self.state_during_send: OutboxState | None = None

    async def send(self, message: OutboxMessage) -> SendResult:
        self.calls += 1
        persisted = await self.repository.get(message.outbox_id)
        self.state_during_send = persisted.state
        if self.fail:
            raise TimeoutError
        return SendResult(external_reference="gate-order:masked")


@pytest.mark.unit
async def test_claim_lease_takeover_increments_fence_and_rejects_stale_worker() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    first = await repository.claim_next("worker-a", now=T0, lease=timedelta(seconds=10))
    assert first is not None

    second = await repository.claim_next(
        "worker-b", now=T0 + timedelta(seconds=11), lease=timedelta(seconds=10)
    )
    assert second is not None
    assert second.fencing_token == first.fencing_token + 1

    with pytest.raises(StaleClaimError, match="stale_claim"):
        await repository.prepare_unknown_in_flight(
            first,
            current_authority=AUTHORITY,
            now=T0 + timedelta(seconds=11),
            fixed_request_expiry=T0 + timedelta(seconds=30),
        )

    current = await repository.get(first.outbox_id)
    assert current.claim_owner == "worker-b"
    assert current.state is OutboxState.CLAIMED


@pytest.mark.unit
async def test_dispatch_commits_unknown_before_send_and_acks_once() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once()

    assert outcome is DispatchOutcome.ACKED
    assert sender.calls == 1
    assert sender.state_during_send is OutboxState.UNKNOWN_IN_FLIGHT
    assert (await repository.get(pending_message().outbox_id)).state is OutboxState.ACKED


@pytest.mark.unit
async def test_epoch_mismatch_blocks_external_send_and_poison_marks_message() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    stale = replace(AUTHORITY, live_epoch=AUTHORITY.live_epoch + 1)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(stale),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once()

    message = await repository.get(pending_message().outbox_id)
    assert outcome is DispatchOutcome.BLOCKED
    assert sender.calls == 0
    assert message.state is OutboxState.POISON
    assert message.poison_reason == "authority_epoch_mismatch"


@pytest.mark.unit
async def test_epoch_mismatch_does_not_block_non_exposure_protective_action() -> None:
    protective = replace(
        pending_message(),
        kind=OutboxKind.GATE_CANCEL,
        exposure_increasing=False,
    )
    repository = InMemoryOutboxRepository([protective])
    sender = RecordingSender(repository)
    current = replace(AUTHORITY, live_epoch=AUTHORITY.live_epoch + 1)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(current),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert await dispatcher.dispatch_once() is DispatchOutcome.ACKED
    assert sender.calls == 1
    assert (await repository.get(protective.outbox_id)).state is OutboxState.ACKED


@pytest.mark.unit
async def test_timeout_leaves_unknown_for_reconciliation_and_never_blind_retries() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository, fail=True)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert await dispatcher.dispatch_once() is DispatchOutcome.UNKNOWN_IN_FLIGHT
    assert await dispatcher.dispatch_once() is DispatchOutcome.EMPTY
    assert sender.calls == 1
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT


@pytest.mark.unit
async def test_message_preserves_all_authority_epochs_through_claim_and_prepare() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    claim = await repository.claim_next("worker-a", now=T0, lease=timedelta(seconds=10))
    assert claim is not None

    prepared = await repository.prepare_unknown_in_flight(
        claim,
        current_authority=AUTHORITY,
        now=T0,
        fixed_request_expiry=T0 + timedelta(seconds=30),
    )

    assert prepared is not None
    assert prepared.authority == AUTHORITY
    assert prepared.execution_attestation_id == AUTHORITY.execution_attestation_id
    assert prepared.live_epoch == AUTHORITY.live_epoch
    assert prepared.risk_policy_epoch == AUTHORITY.risk_policy_epoch


@pytest.mark.unit
async def test_dispatcher_polls_repository_without_in_memory_wakeup_hint() -> None:
    repository = InMemoryOutboxRepository()
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )
    await repository.enqueue(pending_message())

    assert await dispatcher.dispatch_once() is DispatchOutcome.ACKED
    assert sender.calls == 1


@pytest.mark.unit
async def test_authority_store_failure_blocks_before_external_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=UnavailableAuthority(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert await dispatcher.dispatch_once() is DispatchOutcome.BLOCKED
    assert sender.calls == 0
    assert (await repository.get(pending_message().outbox_id)).state is OutboxState.CLAIMED


@pytest.mark.unit
def test_intent_outbox_atomic_pair_requires_matching_authority_epochs() -> None:
    validate_intent_outbox_pair(intent_record(), pending_message())

    mismatched = replace(pending_message(), live_epoch=AUTHORITY.live_epoch + 1)
    with pytest.raises(PersistenceContractError, match="intent_outbox_authority_mismatch"):
        validate_intent_outbox_pair(intent_record(), mismatched)


@pytest.mark.unit
def test_automated_intent_requires_strategy_and_dataset_provenance() -> None:
    with pytest.raises(PersistenceContractError, match="automated_provenance_required"):
        validate_intent_outbox_pair(intent_record(source_type="AUTOMATED"), pending_message())
