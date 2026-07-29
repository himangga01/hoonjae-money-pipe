"""Transactional outbox claim, fencing, and pre-send authority tests."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    OrderAuthorityError,
    _mint_order_authority,
    require_order_authority,
)
from money_pipe.execution.dispatcher import Dispatcher, DispatchOutcome, SendResult
from money_pipe.execution.execution_control import (
    ExecutionControlError,
    ExecutionControlState,
    latch_critical,
    recover_paused_execution,
)
from money_pipe.execution.gate_result import (
    GateOrderDisposition,
    GateOrderResult,
    GateVenueState,
)
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    InMemoryOutboxRepository,
    OutboxClaim,
    OutboxError,
    OutboxKind,
    OutboxMessage,
    OutboxState,
    RepositoryUnavailableError,
    StaleClaimError,
)
from money_pipe.execution.pre_send import PreSendDecision, PreSendReason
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
ORDER_CAPABILITY = _mint_order_authority()
PAYLOAD_FINGERPRINT = "sha256:" + "d" * 64


@pytest.mark.unit
def test_order_authority_is_opaque_nominal_and_factory_minted() -> None:
    assert require_order_authority(ORDER_CAPABILITY) is ORDER_CAPABILITY
    assert repr(ORDER_CAPABILITY) == "OrderAuthorityCapability(<opaque>)"

    with pytest.raises(OrderAuthorityError, match="order_authority_factory_required"):
        OrderAuthorityCapability()
    with pytest.raises(OrderAuthorityError, match="order_authority_required"):
        require_order_authority(object())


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


def ordered_submission(*, sequence: int, state: OutboxState = OutboxState.PENDING) -> OutboxMessage:
    message = OutboxMessage.pending(
        outbox_id=f"018f1e2d-3c4b-7a69-8f11-{sequence + 1:012d}",
        intent_id="018f1e2d-3c4b-7a69-8f12-000000000001",
        idempotency_key=f"logical:ordered-{sequence}",
        kind=OutboxKind.GATE_ORDER,
        payload_ref="payload:018f1e2d-3c4b-7a69-8f13-000000000001",
        exposure_increasing=True,
        authority=AUTHORITY,
        created_at=T0,
        next_retry_at=T0,
        exchange_order_id=f"018f1e2d-3c4b-7a69-8f14-{sequence + 1:012d}",
        submission_sequence=sequence,
    )
    return replace(message, state=state)


@pytest.mark.unit
def test_outbox_submission_binding_is_typed_and_request_window_starts_unset() -> None:
    message = ordered_submission(sequence=2)

    assert message.exchange_order_id == "018f1e2d-3c4b-7a69-8f14-000000000003"
    assert message.submission_sequence == 2
    assert message.request_started_at is None

    with pytest.raises(OutboxError, match="canonical_exchange_order_id_required"):
        replace(message, exchange_order_id="not-a-uuid")
    with pytest.raises(OutboxError, match="nonnegative_submission_sequence_required"):
        replace(message, submission_sequence=-1)
    with pytest.raises(OutboxError, match="nonnegative_submission_sequence_required"):
        replace(message, submission_sequence=True)
    with pytest.raises(OutboxError, match="utc_datetime_required"):
        replace(message, request_started_at=T0.replace(tzinfo=None))


@pytest.mark.unit
async def test_memory_claim_blocks_later_submission_until_predecessor_is_acked() -> None:
    first = ordered_submission(sequence=0)
    second = ordered_submission(sequence=1)
    repository = InMemoryOutboxRepository((second, first))

    first_claim = await repository.claim_next("worker-a", now=T0, lease=timedelta(seconds=30))
    assert first_claim is not None
    assert first_claim.outbox_id == first.outbox_id
    assert await repository.claim_next("worker-b", now=T0, lease=timedelta(seconds=30)) is None

    prepared = await repository.prepare_unknown_in_flight(
        first_claim,
        current_authority=AUTHORITY,
        now=T0,
        fixed_request_expiry=T0 + timedelta(seconds=20),
    )
    assert prepared is not None
    assert prepared.request_started_at == T0
    await repository.acknowledge(
        first_claim,
        SendResult(external_reference="gate-order:first"),
        now=T0 + timedelta(seconds=1),
    )

    second_claim = await repository.claim_next(
        "worker-b",
        now=T0 + timedelta(seconds=1),
        lease=timedelta(seconds=30),
    )
    assert second_claim is not None
    assert second_claim.outbox_id == second.outbox_id


@pytest.mark.unit
async def test_memory_definitive_rejection_acks_current_and_poisons_later_siblings() -> None:
    first = replace(
        ordered_submission(sequence=0),
        exchange_order_id="888ea1db-f709-51d8-9f56-c87b550519e3",
    )
    second = ordered_submission(sequence=1)
    third = ordered_submission(sequence=2)
    repository = InMemoryOutboxRepository((third, second, first))
    claim = await repository.claim_next("worker-a", now=T0, lease=timedelta(seconds=30))
    assert claim is not None
    prepared = await repository.prepare_unknown_in_flight(
        claim,
        current_authority=AUTHORITY,
        now=T0,
        fixed_request_expiry=T0 + timedelta(seconds=20),
    )
    assert prepared is not None
    gate_result = GateOrderResult.build(
        exchange_order_id=first.exchange_order_id or "",
        client_text="t-h1" + "a" * 26,
        logical_submission_hash="sha256:" + "b" * 64,
        gate_order_id=None,
        venue_state=GateVenueState.HTTP_REJECTED,
        requested_quantity=Decimal("1"),
        cumulative_fill=Decimal(0),
        order_left=Decimal("1"),
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )

    await repository.reject_definitively(
        claim,
        SendResult(gate_result.result_hash, gate_result),
        now=T0 + timedelta(seconds=1),
    )

    rejected = await repository.get(first.outbox_id)
    assert rejected.state is OutboxState.ACKED
    assert rejected.external_reference == gate_result.result_hash
    for sibling in (second, third):
        poisoned = await repository.get(sibling.outbox_id)
        assert poisoned.state is OutboxState.POISON
        assert poisoned.poison_reason == "sibling_gate_rejected"


@pytest.mark.unit
async def test_memory_pre_send_poison_also_poisons_later_gate_siblings() -> None:
    first = ordered_submission(sequence=0)
    second = ordered_submission(sequence=1)
    repository = InMemoryOutboxRepository((second, first))
    claim = await repository.claim_next("worker-a", now=T0, lease=timedelta(seconds=30))
    assert claim is not None
    assert await repository.prepare_unknown_in_flight(
        claim,
        current_authority=AUTHORITY,
        now=T0,
        fixed_request_expiry=T0 + timedelta(seconds=20),
    ) is not None

    await repository.poison_unknown_in_flight(
        claim,
        reason="pre_send_quote_stale",
        now=T0 + timedelta(seconds=1),
    )

    assert (await repository.get(first.outbox_id)).poison_reason == "pre_send_quote_stale"
    blocked = await repository.get(second.outbox_id)
    assert blocked.state is OutboxState.POISON
    assert blocked.poison_reason == "sibling_gate_blocked"


@pytest.mark.unit
async def test_memory_first_fill_protection_claims_before_remaining_entry() -> None:
    filled_entry = replace(
        ordered_submission(sequence=0),
        state=OutboxState.ACKED,
    )
    remaining_entry = ordered_submission(sequence=1)
    stop = replace(
        ordered_submission(sequence=2),
        exposure_increasing=False,
    )
    repository = InMemoryOutboxRepository((remaining_entry, stop, filled_entry))

    claim = await repository.claim_next(
        "protection-worker",
        now=T0,
        lease=timedelta(seconds=30),
    )

    assert claim is not None
    assert claim.outbox_id == stop.outbox_id


@pytest.mark.unit
async def test_memory_safe_poisoned_protection_predecessor_does_not_block_replacement() -> None:
    superseded_stop = replace(
        ordered_submission(sequence=2),
        exposure_increasing=False,
        state=OutboxState.POISON,
        poison_reason="superseded_before_send",
    )
    replacement_stop = replace(
        ordered_submission(sequence=3),
        exposure_increasing=False,
    )
    repository = InMemoryOutboxRepository((replacement_stop, superseded_stop))

    claim = await repository.claim_next(
        "protection-worker",
        now=T0,
        lease=timedelta(seconds=30),
    )

    assert claim is not None
    assert claim.outbox_id == replacement_stop.outbox_id


@pytest.mark.unit
async def test_memory_unsafe_poisoned_protection_predecessor_blocks_replacement() -> None:
    uncertain_stop = replace(
        ordered_submission(sequence=2),
        exposure_increasing=False,
        state=OutboxState.POISON,
        poison_reason="gate_submission_unknown",
    )
    replacement_stop = replace(
        ordered_submission(sequence=3),
        exposure_increasing=False,
    )
    repository = InMemoryOutboxRepository((replacement_stop, uncertain_stop))

    claim = await repository.claim_next(
        "protection-worker",
        now=T0,
        lease=timedelta(seconds=30),
    )

    assert claim is None


@pytest.mark.unit
async def test_memory_entry_rejection_preserves_later_protection_order() -> None:
    first = replace(
        ordered_submission(sequence=0),
        exchange_order_id="888ea1db-f709-51d8-9f56-c87b550519e3",
    )
    remaining_entry = ordered_submission(sequence=1)
    stop = replace(
        ordered_submission(sequence=2),
        exposure_increasing=False,
        next_retry_at=T0 + timedelta(seconds=2),
    )
    repository = InMemoryOutboxRepository((stop, remaining_entry, first))
    claim = await repository.claim_next(
        "entry-worker",
        now=T0,
        lease=timedelta(seconds=30),
    )
    assert claim is not None
    assert await repository.prepare_unknown_in_flight(
        claim,
        current_authority=AUTHORITY,
        now=T0,
        fixed_request_expiry=T0 + timedelta(seconds=20),
    ) is not None
    result = GateOrderResult.build(
        exchange_order_id=first.exchange_order_id or "",
        client_text="t-h1" + "a" * 26,
        logical_submission_hash="sha256:" + "b" * 64,
        gate_order_id=None,
        venue_state=GateVenueState.HTTP_REJECTED,
        requested_quantity=Decimal("1"),
        cumulative_fill=Decimal(0),
        order_left=Decimal("1"),
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )

    await repository.reject_definitively(
        claim,
        SendResult(result.result_hash, result),
        now=T0 + timedelta(seconds=1),
    )

    assert (await repository.get(remaining_entry.outbox_id)).state is OutboxState.POISON
    assert (await repository.get(stop.outbox_id)).state is OutboxState.PENDING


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


class SequencedAuthority:
    def __init__(self, values: tuple[AuthorityEpochs, ...]) -> None:
        self.values = values
        self.calls = 0

    async def current(self) -> AuthorityEpochs:
        value = self.values[self.calls]
        self.calls += 1
        return value


class StaticPreSendGuard:
    def __init__(
        self,
        decision: PreSendDecision | None = None,
        *,
        protection_decision: PreSendDecision | None = None,
        fail: bool = False,
    ) -> None:
        self.decision = decision or PreSendDecision(
            True,
            PreSendReason.ALLOWED,
            PAYLOAD_FINGERPRINT,
            T0,
        )
        self.protection_decision = protection_decision or self.decision
        self.fail = fail
        self.calls: list[tuple[str, str, AuthorityEpochs]] = []
        self.protection_calls: list[tuple[str, str, AuthorityEpochs]] = []

    async def check(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision:
        self.calls.append((payload_ref, intent_id, authority))
        if self.fail:
            raise RuntimeError("synthetic_guard_failure")
        return self.decision

    async def check_protection(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision:
        self.protection_calls.append((payload_ref, intent_id, authority))
        if self.fail:
            raise RuntimeError("synthetic_guard_failure")
        return self.protection_decision


class PoisonFailingRepository(InMemoryOutboxRepository):
    async def poison_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        del claim, reason, now
        raise RepositoryUnavailableError("repository_unavailable")


class FenceFailingRepository(InMemoryOutboxRepository):
    @asynccontextmanager
    async def hold_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
        capability: OrderAuthorityCapability,
    ):
        del claim, expected_authority, now, capability
        raise RepositoryUnavailableError("repository_unavailable")
        yield


class RecordingPoisonRepository(InMemoryOutboxRepository):
    def __init__(self, messages: tuple[OutboxMessage, ...]) -> None:
        super().__init__(messages)
        self.poisoned_at: datetime | None = None

    async def poison_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        self.poisoned_at = now
        await super().poison_unknown_in_flight(claim, reason=reason, now=now)


class RecordingSender:
    def __init__(
        self,
        repository: InMemoryOutboxRepository,
        *,
        fail: bool = False,
        reconcile_fail: bool = False,
        reconcile_matches: tuple[SendResult, ...] | None = None,
    ) -> None:
        self.repository = repository
        self.fail = fail
        self.reconcile_fail = reconcile_fail
        self.reconcile_matches = (
            (SendResult(external_reference="gate-order:reconciled"),)
            if reconcile_matches is None
            else reconcile_matches
        )
        self.calls = 0
        self.reconcile_calls = 0
        self.capabilities: list[OrderAuthorityCapability] = []
        self.state_during_send: OutboxState | None = None
        self.payload_fingerprints: list[str | None] = []
        self.lock_held_during_send = False

    async def send(
        self,
        message: OutboxMessage,
        *,
        payload_fingerprint: str | None,
        capability: OrderAuthorityCapability,
    ) -> SendResult:
        require_order_authority(capability)
        self.calls += 1
        self.lock_held_during_send = self.repository._lock.locked()
        self.capabilities.append(capability)
        self.payload_fingerprints.append(payload_fingerprint)
        self.state_during_send = message.state
        if self.fail:
            raise TimeoutError
        return SendResult(external_reference="gate-order:masked")

    async def reconcile(self, message: OutboxMessage) -> tuple[SendResult, ...]:
        self.reconcile_calls += 1
        persisted = await self.repository.get(message.outbox_id)
        assert persisted.state is OutboxState.UNKNOWN_IN_FLIGHT
        if self.reconcile_fail:
            raise TimeoutError
        return self.reconcile_matches


class TakeoverDuringGuard:
    def __init__(self, repository: InMemoryOutboxRepository) -> None:
        self.repository = repository

    async def check(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision:
        del payload_ref, intent_id, authority
        takeover = await self.repository.claim_unknown_in_flight(
            "worker-b",
            now=T0 + timedelta(seconds=31),
            lease=timedelta(seconds=30),
        )
        assert takeover is not None
        return PreSendDecision(True, PreSendReason.ALLOWED, PAYLOAD_FINGERPRINT, T0)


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
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    assert outcome is DispatchOutcome.ACKED
    assert sender.calls == 1
    assert sender.capabilities == [ORDER_CAPABILITY]
    assert sender.payload_fingerprints == [PAYLOAD_FINGERPRINT]
    assert sender.state_during_send is OutboxState.UNKNOWN_IN_FLIGHT
    assert (await repository.get(pending_message().outbox_id)).state is OutboxState.ACKED


@pytest.mark.unit
async def test_authority_change_after_allowed_guard_poison_blocks_external_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    changed = replace(AUTHORITY, live_epoch=AUTHORITY.live_epoch + 1)
    authority = SequencedAuthority((AUTHORITY, AUTHORITY, changed))
    dispatcher = Dispatcher(
        repository=repository,
        authority=authority,
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    message = await repository.get(pending_message().outbox_id)
    assert outcome is DispatchOutcome.BLOCKED
    assert authority.calls == 3
    assert sender.calls == 0
    assert message.state is OutboxState.POISON
    assert message.poison_reason == "authority_epoch_mismatch"


@pytest.mark.unit
async def test_expired_send_lease_after_allowed_guard_blocks_external_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    moments = iter((T0, T0 + timedelta(seconds=2)))
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: next(moments),
        claim_lease=timedelta(seconds=1),
        request_ttl=timedelta(seconds=30),
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    assert outcome is DispatchOutcome.BLOCKED
    assert sender.calls == 0
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT


@pytest.mark.unit
async def test_fence_takeover_during_allowed_guard_blocks_stale_worker_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    moments = iter((T0, T0 + timedelta(seconds=31)))
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=TakeoverDuringGuard(repository),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: next(moments),
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    current = await repository.get(pending_message().outbox_id)
    assert outcome is DispatchOutcome.BLOCKED
    assert sender.calls == 0
    assert current.claim_owner == "worker-b"
    assert current.fencing_token == 2


@pytest.mark.unit
async def test_fixed_request_expiry_after_allowed_guard_blocks_external_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    moments = iter((T0, T0 + timedelta(seconds=2)))
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: next(moments),
        claim_lease=timedelta(seconds=30),
        request_ttl=timedelta(seconds=1),
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    assert outcome is DispatchOutcome.BLOCKED
    assert sender.calls == 0
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT


@pytest.mark.unit
async def test_send_fence_repository_failure_blocks_external_send() -> None:
    repository = FenceFailingRepository([pending_message()])
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    assert outcome is DispatchOutcome.BLOCKED
    assert sender.calls == 0
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT


@pytest.mark.unit
async def test_memory_send_fence_atomically_poison_authority_mismatch() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    claim = await repository.claim_next(
        "worker-a",
        now=T0,
        lease=timedelta(seconds=30),
    )
    assert claim is not None
    prepared = await repository.prepare_unknown_in_flight(
        claim,
        current_authority=AUTHORITY,
        now=T0,
        fixed_request_expiry=T0 + timedelta(seconds=20),
    )
    assert prepared is not None
    changed = replace(AUTHORITY, risk_policy_epoch=AUTHORITY.risk_policy_epoch + 1)

    assert not await repository.verify_send_fence(
        claim,
        expected_authority=changed,
        now=T0 + timedelta(seconds=1),
    )

    current = await repository.get(claim.outbox_id)
    assert current.state is OutboxState.POISON
    assert current.poison_reason == "authority_epoch_mismatch"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("claim_lease", "request_ttl", "checked_at"),
    [
        (timedelta(seconds=30), timedelta(seconds=20), T0 + timedelta(seconds=1)),
        (timedelta(seconds=1), timedelta(seconds=20), T0 + timedelta(seconds=2)),
        (timedelta(seconds=30), timedelta(seconds=1), T0 + timedelta(seconds=2)),
    ],
    ids=("valid", "lease-expired", "request-expired"),
)
async def test_memory_send_fence_requires_live_lease_and_request_window(
    claim_lease: timedelta,
    request_ttl: timedelta,
    checked_at: datetime,
) -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    claim = await repository.claim_next("worker-a", now=T0, lease=claim_lease)
    assert claim is not None
    assert (
        await repository.prepare_unknown_in_flight(
            claim,
            current_authority=AUTHORITY,
            now=T0,
            fixed_request_expiry=T0 + request_ttl,
        )
        is not None
    )

    verified = await repository.verify_send_fence(
        claim,
        expected_authority=AUTHORITY,
        now=checked_at,
    )

    assert verified is (claim_lease > checked_at - T0 and request_ttl > checked_at - T0)


@pytest.mark.unit
async def test_epoch_mismatch_blocks_external_send_and_poison_marks_message() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    stale = replace(AUTHORITY, live_epoch=AUTHORITY.live_epoch + 1)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(stale),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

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
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.ACKED
    assert sender.calls == 1
    assert sender.payload_fingerprints == [None]
    assert (await repository.get(protective.outbox_id)).state is OutboxState.ACKED


@pytest.mark.unit
async def test_timeout_leaves_unknown_for_reconciliation_and_never_blind_retries() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository, fail=True)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert (
        await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)
        is DispatchOutcome.UNKNOWN_IN_FLIGHT
    )
    assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.EMPTY
    assert sender.calls == 1
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT


@pytest.mark.unit
async def test_send_holds_account_lock_through_external_post() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.ACKED
    assert sender.lock_held_during_send is True


@pytest.mark.unit
async def test_unknown_after_post_pauses_account_idempotently() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository, fail=True)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert (
        await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)
        is DispatchOutcome.UNKNOWN_IN_FLIGHT
    )
    control = await repository.execution_control_for(pending_message().intent_id)
    incident = await repository.open_incident_for(pending_message().intent_id)
    assert control.state is ExecutionControlState.PAUSE_NEW_EXPOSURE
    assert control.reason == "gate_submission_unknown"
    assert incident is not None
    assert incident.reason == "gate_submission_unknown"

    claim = OutboxClaim(
        pending_message().outbox_id,
        "dispatcher-a",
        1,
        T0 + timedelta(seconds=30),
    )
    await repository.record_submission_unknown(
        claim,
        reason="gate_submission_unknown",
        occurred_at=T0,
        capability=ORDER_CAPABILITY,
    )
    assert (
        await repository.execution_control_for(pending_message().intent_id)
    ).incident_epoch == control.incident_epoch


@pytest.mark.unit
async def test_paused_account_blocks_new_exposure_but_allows_protection() -> None:
    exposure = pending_message()
    protective = replace(
        pending_message(suffix=2),
        intent_id=exposure.intent_id,
        kind=OutboxKind.GATE_CANCEL,
        exposure_increasing=False,
        next_retry_at=T0 + timedelta(seconds=1),
    )
    repository = InMemoryOutboxRepository((exposure, protective))
    exposure_claim = await repository.claim_next(
        "worker-a",
        now=T0,
        lease=timedelta(seconds=30),
    )
    assert exposure_claim is not None
    assert (
        await repository.prepare_unknown_in_flight(
            exposure_claim,
            current_authority=AUTHORITY,
            now=T0,
            fixed_request_expiry=T0 + timedelta(seconds=20),
        )
        is not None
    )
    await repository.record_submission_unknown(
        exposure_claim,
        reason="gate_submission_unknown",
        occurred_at=T0,
        capability=ORDER_CAPABILITY,
    )

    async with repository.hold_send_fence(
        exposure_claim,
        expected_authority=AUTHORITY,
        now=T0 + timedelta(seconds=1),
        capability=ORDER_CAPABILITY,
    ) as fence:
        assert fence is None

    protective_claim = await repository.claim_next(
        "worker-b",
        now=T0 + timedelta(seconds=1),
        lease=timedelta(seconds=30),
    )
    assert protective_claim is not None
    assert (
        await repository.prepare_unknown_in_flight(
            protective_claim,
            current_authority=AUTHORITY,
            now=T0 + timedelta(seconds=1),
            fixed_request_expiry=T0 + timedelta(seconds=20),
        )
        is not None
    )
    async with repository.hold_send_fence(
        protective_claim,
        expected_authority=AUTHORITY,
        now=T0 + timedelta(seconds=2),
        capability=ORDER_CAPABILITY,
    ) as fence:
        assert fence is not None


@pytest.mark.unit
async def test_latched_critical_never_auto_recovers_and_pause_recovery_is_fenced() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    claim = await repository.claim_next(
        "worker-a",
        now=T0,
        lease=timedelta(seconds=30),
    )
    assert claim is not None
    assert (
        await repository.prepare_unknown_in_flight(
            claim,
            current_authority=AUTHORITY,
            now=T0,
            fixed_request_expiry=T0 + timedelta(seconds=20),
        )
        is not None
    )
    await repository.record_submission_unknown(
        claim,
        reason="gate_submission_unknown",
        occurred_at=T0,
        capability=ORDER_CAPABILITY,
    )
    paused = await repository.execution_control_for(pending_message().intent_id)
    with pytest.raises(ExecutionControlError, match="stale_execution_recovery"):
        recover_paused_execution(
            paused,
            expected_incident_epoch=paused.incident_epoch,
            expected_version=paused.version + 1,
            reconciliation_ref="sha256:" + "a" * 64,
            occurred_at=T0 + timedelta(seconds=1),
        )
    recovered = recover_paused_execution(
        paused,
        expected_incident_epoch=paused.incident_epoch,
        expected_version=paused.version,
        reconciliation_ref="sha256:" + "a" * 64,
        occurred_at=T0 + timedelta(seconds=1),
    )
    assert recovered.state is ExecutionControlState.RUNNING

    latched = latch_critical(
        paused,
        reason="stop_failure",
        occurred_at=T0 + timedelta(seconds=1),
    )
    with pytest.raises(
        ExecutionControlError,
        match="critical_latch_requires_explicit_closure",
    ):
        recover_paused_execution(
            latched,
            expected_incident_epoch=latched.incident_epoch,
            expected_version=latched.version,
            reconciliation_ref="sha256:" + "b" * 64,
            occurred_at=T0 + timedelta(seconds=2),
        )


@pytest.mark.unit
async def test_expired_unknown_recovery_claim_is_fenced_without_reopening_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    original = await repository.claim_next(
        "crashed-worker",
        now=T0,
        lease=timedelta(seconds=30),
    )
    assert original is not None
    prepared = await repository.prepare_unknown_in_flight(
        original,
        current_authority=AUTHORITY,
        now=T0,
        fixed_request_expiry=T0 + timedelta(seconds=30),
    )
    assert prepared is not None

    assert (
        await repository.claim_unknown_in_flight(
            "recovery-early",
            now=T0 + timedelta(seconds=29),
            lease=timedelta(seconds=10),
        )
        is None
    )
    first = await repository.claim_unknown_in_flight(
        "recovery-a",
        now=T0 + timedelta(seconds=31),
        lease=timedelta(seconds=10),
    )
    assert first is not None
    assert first.fencing_token == original.fencing_token + 1
    assert (
        await repository.claim_unknown_in_flight(
            "recovery-b",
            now=T0 + timedelta(seconds=31),
            lease=timedelta(seconds=10),
        )
        is None
    )
    second = await repository.claim_unknown_in_flight(
        "recovery-b",
        now=T0 + timedelta(seconds=42),
        lease=timedelta(seconds=10),
    )
    assert second is not None
    assert second.fencing_token == first.fencing_token + 1

    with pytest.raises(StaleClaimError, match="stale_claim"):
        await repository.acknowledge(
            first,
            SendResult(external_reference="gate-order:stale"),
            now=T0 + timedelta(seconds=42),
        )


@pytest.mark.unit
async def test_restart_reconciles_expired_unknown_once_without_calling_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    original = await repository.claim_next(
        "crashed-worker",
        now=T0,
        lease=timedelta(seconds=30),
    )
    assert original is not None
    assert (
        await repository.prepare_unknown_in_flight(
            original,
            current_authority=AUTHORITY,
            now=T0,
            fixed_request_expiry=T0 + timedelta(seconds=30),
        )
        is not None
    )
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="recovery-worker",
        clock=lambda: T0 + timedelta(seconds=31),
    )

    assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.ACKED
    recovered = await repository.get(pending_message().outbox_id)
    assert recovered.state is OutboxState.ACKED
    assert recovered.external_reference == "gate-order:reconciled"
    assert sender.calls == 0
    assert sender.reconcile_calls == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    "matches",
    [
        (),
        (
            SendResult(external_reference="gate-order:first"),
            SendResult(external_reference="gate-order:second"),
        ),
    ],
)
async def test_ambiguous_unknown_reconciliation_never_acks_or_calls_send(
    matches: tuple[SendResult, ...],
) -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    original = await repository.claim_next(
        "crashed-worker",
        now=T0,
        lease=timedelta(seconds=30),
    )
    assert original is not None
    assert (
        await repository.prepare_unknown_in_flight(
            original,
            current_authority=AUTHORITY,
            now=T0,
            fixed_request_expiry=T0 + timedelta(seconds=30),
        )
        is not None
    )
    sender = RecordingSender(repository, reconcile_matches=matches)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="recovery-worker",
        clock=lambda: T0 + timedelta(seconds=31),
    )

    assert (
        await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)
        is DispatchOutcome.UNKNOWN_IN_FLIGHT
    )
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT
    assert sender.calls == 0
    assert sender.reconcile_calls == 1


@pytest.mark.unit
async def test_unknown_reconciliation_error_keeps_unknown_without_calling_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    original = await repository.claim_next(
        "crashed-worker",
        now=T0,
        lease=timedelta(seconds=30),
    )
    assert original is not None
    assert (
        await repository.prepare_unknown_in_flight(
            original,
            current_authority=AUTHORITY,
            now=T0,
            fixed_request_expiry=T0 + timedelta(seconds=30),
        )
        is not None
    )
    sender = RecordingSender(repository, reconcile_fail=True)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="recovery-worker",
        clock=lambda: T0 + timedelta(seconds=31),
    )

    assert (
        await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)
        is DispatchOutcome.UNKNOWN_IN_FLIGHT
    )
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT
    assert sender.calls == 0
    assert sender.reconcile_calls == 1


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
async def test_deterministic_pre_send_rejection_poison_marks_unknown_row() -> None:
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

    await repository.poison_unknown_in_flight(
        claim,
        reason="pre_send_quote_stale",
        now=T0 + timedelta(seconds=1),
    )

    poisoned = await repository.get(claim.outbox_id)
    assert poisoned.state is OutboxState.POISON
    assert poisoned.poison_reason == "pre_send_quote_stale"
    assert poisoned.claim_owner is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "reason",
    [
        pytest.param(PreSendReason.QUOTE_STALE, id="stale-quote"),
        pytest.param(PreSendReason.ADVERSE_PRICE, id="adverse-price"),
        pytest.param(PreSendReason.METADATA_CHANGED, id="context-change"),
        pytest.param(PreSendReason.RISK_REJECTED, id="risk-change"),
        pytest.param(PreSendReason.RESERVATION_MISSING, id="reservation-change"),
    ],
)
async def test_pre_send_denial_poison_marks_row_without_external_send(
    reason: PreSendReason,
) -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    guard = StaticPreSendGuard(PreSendDecision(False, reason, PAYLOAD_FINGERPRINT, T0))
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=guard,
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    poisoned = await repository.get(pending_message().outbox_id)
    assert outcome is DispatchOutcome.BLOCKED
    assert sender.calls == 0
    assert poisoned.state is OutboxState.POISON
    assert poisoned.poison_reason == f"pre_send_{reason.value.lower()}"
    assert guard.calls == [(pending_message().payload_ref, pending_message().intent_id, AUTHORITY)]


@pytest.mark.unit
async def test_guard_uses_authority_and_clock_read_after_unknown_commit() -> None:
    current = replace(AUTHORITY, live_epoch=AUTHORITY.live_epoch + 1)
    authority = SequencedAuthority((AUTHORITY, current))
    repository = RecordingPoisonRepository((pending_message(),))
    sender = RecordingSender(repository)
    guard = StaticPreSendGuard(
        PreSendDecision(
            False,
            PreSendReason.AUTHORITY_CHANGED,
            PAYLOAD_FINGERPRINT,
            T0 + timedelta(seconds=1),
        )
    )
    moments = iter((T0, T0 + timedelta(seconds=1)))
    dispatcher = Dispatcher(
        repository=repository,
        authority=authority,
        pre_send_guard=guard,
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: next(moments),
    )

    assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.BLOCKED
    assert authority.calls == 2
    assert guard.calls == [(pending_message().payload_ref, pending_message().intent_id, current)]
    assert repository.poisoned_at == T0 + timedelta(seconds=1)
    assert sender.calls == 0


@pytest.mark.unit
async def test_guard_exception_leaves_unknown_and_never_sends() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(fail=True),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    assert outcome is DispatchOutcome.UNKNOWN_IN_FLIGHT
    assert sender.calls == 0
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT


@pytest.mark.unit
async def test_pre_send_poison_failure_leaves_unknown_and_never_sends() -> None:
    repository = PoisonFailingRepository([pending_message()])
    sender = RecordingSender(repository)
    guard = StaticPreSendGuard(
        PreSendDecision(
            False,
            PreSendReason.RISK_REJECTED,
            PAYLOAD_FINGERPRINT,
            T0,
        )
    )
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=guard,
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    outcome = await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)

    assert outcome is DispatchOutcome.UNKNOWN_IN_FLIGHT
    assert sender.calls == 0
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT


@pytest.mark.unit
async def test_protection_gate_order_uses_protection_guard_not_entry_preview_guard() -> None:
    gate_order = replace(pending_message(), exposure_increasing=False)
    repository = InMemoryOutboxRepository([gate_order])
    sender = RecordingSender(repository)
    guard = StaticPreSendGuard(
        PreSendDecision(
            False,
            PreSendReason.PREVIEW_EXPIRED,
            PAYLOAD_FINGERPRINT,
            T0,
        ),
        protection_decision=PreSendDecision(
            True,
            PreSendReason.ALLOWED,
            PAYLOAD_FINGERPRINT,
            T0,
        ),
    )
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=guard,
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.ACKED
    assert sender.calls == 1
    assert guard.calls == []
    assert guard.protection_calls == [
        (gate_order.payload_ref, gate_order.intent_id, AUTHORITY)
    ]


@pytest.mark.unit
async def test_allowed_decision_without_verified_fingerprint_fails_closed() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(PreSendDecision(True, PreSendReason.ALLOWED, None, T0)),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert (
        await dispatcher.dispatch_once(capability=ORDER_CAPABILITY)
        is DispatchOutcome.UNKNOWN_IN_FLIGHT
    )
    assert sender.calls == 0
    assert (
        await repository.get(pending_message().outbox_id)
    ).state is OutboxState.UNKNOWN_IN_FLIGHT


@pytest.mark.unit
async def test_dispatcher_polls_repository_without_in_memory_wakeup_hint() -> None:
    repository = InMemoryOutboxRepository()
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=StaticAuthority(AUTHORITY),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )
    await repository.enqueue(pending_message(), capability=ORDER_CAPABILITY)

    assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.ACKED
    assert sender.calls == 1


@pytest.mark.unit
async def test_authority_store_failure_blocks_before_external_send() -> None:
    repository = InMemoryOutboxRepository([pending_message()])
    sender = RecordingSender(repository)
    dispatcher = Dispatcher(
        repository=repository,
        authority=UnavailableAuthority(),
        pre_send_guard=StaticPreSendGuard(),
        sender=sender,
        owner_id="dispatcher-a",
        clock=lambda: T0,
    )

    assert await dispatcher.dispatch_once(capability=ORDER_CAPABILITY) is DispatchOutcome.BLOCKED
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
