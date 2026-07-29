"""Dispatcher routing for definitive single-leg Gate rejections."""

from dataclasses import replace
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

import pytest

from money_pipe.execution.authority import (
    OrderAuthorityCapability,
    _mint_order_authority,
)
from money_pipe.execution.dispatcher import Dispatcher, DispatchOutcome, SendResult
from money_pipe.execution.gate_result import (
    GateOrderDisposition,
    GateOrderResult,
    GateVenueState,
    VenueOrderState,
)
from money_pipe.execution.outbox import (
    AuthorityEpochs,
    OutboxClaim,
    OutboxKind,
    OutboxMessage,
    OutboxState,
)
from money_pipe.execution.pre_send import PreSendDecision, PreSendReason

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 17, tzinfo=UTC)
AUTHORITY = AuthorityEpochs("sha256:" + "a" * 64, 7, 11)
CAPABILITY = _mint_order_authority()


def _message(*, unknown: bool = False) -> OutboxMessage:
    pending = OutboxMessage.pending(
        outbox_id="018f1e2d-3c4b-7a69-8f01-000000000001",
        intent_id="018f1e2d-3c4b-7a69-8f02-000000000001",
        idempotency_key="logical:definitive-rejection-0",
        kind=OutboxKind.GATE_ORDER,
        payload_ref="payload:018f1e2d-3c4b-7a69-8f03-000000000001",
        exposure_increasing=True,
        authority=AUTHORITY,
        created_at=NOW,
        next_retry_at=NOW,
        exchange_order_id=str(uuid5(NAMESPACE_URL, "definitive-rejection-order")),
        submission_sequence=0,
    )
    if not unknown:
        return pending
    return replace(
        pending,
        state=OutboxState.UNKNOWN_IN_FLIGHT,
        claim_owner="crashed-worker",
        fencing_token=1,
        claim_until=NOW,
        attempt=1,
        fixed_request_expiry=NOW,
        request_started_at=NOW - timedelta(seconds=30),
    )


def _rejected() -> SendResult:
    result = GateOrderResult.build(
        exchange_order_id=str(uuid5(NAMESPACE_URL, "definitive-rejection-order")),
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "e" * 64,
        gate_order_id=None,
        venue_state=GateVenueState.HTTP_REJECTED,
        requested_quantity=Decimal("1"),
        cumulative_fill=Decimal(0),
        order_left=Decimal("1"),
        fills=(),
        finish_as=None,
        disposition=GateOrderDisposition.REJECTED,
    )
    return SendResult(result.result_hash, result)


class _Authority:
    async def current(self) -> AuthorityEpochs:
        return AUTHORITY


class _Guard:
    async def check(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision:
        del payload_ref, intent_id
        assert authority == AUTHORITY
        return PreSendDecision(True, PreSendReason.ALLOWED, "sha256:" + "d" * 64, NOW)


class _Sender:
    def __init__(self, result: SendResult) -> None:
        self.result = result
        self.send_calls = 0
        self.reconcile_calls = 0

    async def send(
        self,
        message: OutboxMessage,
        *,
        payload_fingerprint: str | None,
        capability: OrderAuthorityCapability,
    ) -> SendResult:
        del message, capability
        assert payload_fingerprint == "sha256:" + "d" * 64
        self.send_calls += 1
        return self.result

    async def reconcile(self, message: OutboxMessage) -> tuple[SendResult, ...]:
        del message
        self.reconcile_calls += 1
        return (self.result,)


class _Repository:
    def __init__(self, *, recovery: bool, prior_exposure: bool) -> None:
        self.message = _message(unknown=recovery)
        self.recovery = recovery
        self.prior_exposure = prior_exposure
        self.acknowledgements = 0
        self.rejections: list[tuple[OutboxClaim, SendResult, datetime]] = []
        self.current_leg_terminated = False
        self.sibling_legs_terminated = False
        self.reservation_state: str | None = None

    async def claim_unknown_in_flight(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        if not self.recovery:
            return None
        self.recovery = False
        self.message = replace(
            self.message,
            claim_owner=owner,
            fencing_token=self.message.fencing_token + 1,
            claim_until=now + lease,
        )
        return self._claim()

    async def claim_next(
        self,
        owner: str,
        *,
        now: datetime,
        lease: timedelta,
    ) -> OutboxClaim | None:
        self.message = replace(
            self.message,
            state=OutboxState.CLAIMED,
            claim_owner=owner,
            fencing_token=1,
            claim_until=now + lease,
            attempt=1,
        )
        return self._claim()

    async def prepare_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        current_authority: AuthorityEpochs,
        now: datetime,
        fixed_request_expiry: datetime,
    ) -> OutboxMessage:
        del claim
        assert current_authority == AUTHORITY
        self.message = replace(
            self.message,
            state=OutboxState.UNKNOWN_IN_FLIGHT,
            fixed_request_expiry=fixed_request_expiry,
            request_started_at=now,
        )
        return self.message

    async def verify_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
    ) -> bool:
        del claim, now
        return expected_authority == AUTHORITY

    @asynccontextmanager
    async def hold_send_fence(
        self,
        claim: OutboxClaim,
        *,
        expected_authority: AuthorityEpochs,
        now: datetime,
        capability: OrderAuthorityCapability,
    ):
        del claim, now, capability
        assert expected_authority == AUTHORITY

        class Fence:
            message = self.message

            async def mark_submission_unknown(
                self,
                *,
                reason: str,
                occurred_at: datetime,
            ) -> None:
                del reason, occurred_at

        yield Fence()

    async def record_submission_unknown(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        occurred_at: datetime,
        capability: OrderAuthorityCapability,
    ) -> None:
        del claim, reason, occurred_at, capability

    async def acknowledge(
        self,
        claim: OutboxClaim,
        result: SendResult,
        *,
        now: datetime,
    ) -> None:
        del claim, result, now
        self.acknowledgements += 1
        raise AssertionError("rejected_result_must_not_use_acknowledge")

    async def reject_definitively(
        self,
        claim: OutboxClaim,
        result: SendResult,
        *,
        now: datetime,
    ) -> None:
        self.rejections.append((claim, result, now))
        self.current_leg_terminated = True
        self.sibling_legs_terminated = True
        self.reservation_state = "SUBMITTED" if self.prior_exposure else "RELEASED"

    async def get(self, outbox_id: str) -> OutboxMessage:
        assert outbox_id == self.message.outbox_id
        return self.message

    async def poison_unknown_in_flight(
        self,
        claim: OutboxClaim,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        del claim, reason, now
        raise AssertionError("poison_not_expected")

    def _claim(self) -> OutboxClaim:
        assert self.message.claim_owner is not None
        assert self.message.claim_until is not None
        return OutboxClaim(
            self.message.outbox_id,
            self.message.claim_owner,
            self.message.fencing_token,
            self.message.claim_until,
        )


@pytest.mark.parametrize(
    ("prior_exposure", "reservation_state"),
    [(False, "RELEASED"), (True, "SUBMITTED")],
)
async def test_rejected_write_uses_atomic_terminal_path_not_acknowledge(
    prior_exposure: bool,
    reservation_state: str,
) -> None:
    rejected = _rejected()
    repository = _Repository(recovery=False, prior_exposure=prior_exposure)
    sender = _Sender(rejected)
    dispatcher = Dispatcher(
        repository=repository,
        authority=_Authority(),
        pre_send_guard=_Guard(),
        sender=sender,
        owner_id="worker-a",
        clock=lambda: NOW,
    )

    outcome = await dispatcher.dispatch_once(capability=CAPABILITY)

    assert outcome is DispatchOutcome.BLOCKED
    assert sender.send_calls == 1
    assert repository.acknowledgements == 0
    assert len(repository.rejections) == 1
    assert repository.rejections[0][1] is rejected
    assert repository.current_leg_terminated is True
    assert repository.sibling_legs_terminated is True
    assert repository.reservation_state == reservation_state


async def test_reconciled_rejection_uses_the_same_atomic_terminal_path() -> None:
    rejected = _rejected()
    repository = _Repository(recovery=True, prior_exposure=False)
    sender = _Sender(rejected)
    dispatcher = Dispatcher(
        repository=repository,
        authority=_Authority(),
        pre_send_guard=_Guard(),
        sender=sender,
        owner_id="recovery-worker",
        clock=lambda: NOW + timedelta(seconds=1),
    )

    outcome = await dispatcher.dispatch_once(capability=CAPABILITY)

    assert outcome is DispatchOutcome.BLOCKED
    assert sender.send_calls == 0
    assert sender.reconcile_calls == 1
    assert repository.acknowledgements == 0
    assert len(repository.rejections) == 1
    assert repository.reservation_state == "RELEASED"


@pytest.mark.parametrize("recovery", (False, True))
async def test_cancel_terminal_failure_is_merged_not_routed_as_submission_rejection(
    recovery: bool,
) -> None:
    result = GateOrderResult.build(
        exchange_order_id=str(uuid5(NAMESPACE_URL, "definitive-rejection-order")),
        client_text="t-h1aaaaaaaaaaaaaaaaaaaaaaaaaa",
        logical_submission_hash="sha256:" + "e" * 64,
        gate_order_id="9001",
        venue_state=VenueOrderState.FAILED,
        requested_quantity=Decimal("1"),
        cumulative_fill=Decimal(0),
        order_left=Decimal("1"),
        fills=(),
        finish_as="failed",
        disposition=GateOrderDisposition.REJECTED,
    )
    receipt = SendResult(result.result_hash, result)

    class CancelRepository(_Repository):
        async def acknowledge(
            self,
            claim: OutboxClaim,
            received: SendResult,
            *,
            now: datetime,
        ) -> None:
            del claim, now
            assert received is receipt
            self.acknowledgements += 1

        async def reject_definitively(
            self,
            claim: OutboxClaim,
            received: SendResult,
            *,
            now: datetime,
        ) -> None:
            del claim, received, now
            raise AssertionError("cancel_result_must_not_use_submission_rejection")

    class CancelSender(_Sender):
        async def send(
            self,
            message: OutboxMessage,
            *,
            payload_fingerprint: str | None,
            capability: OrderAuthorityCapability,
        ) -> SendResult:
            del message, capability
            assert payload_fingerprint is None
            self.send_calls += 1
            return self.result

    repository = CancelRepository(
        recovery=recovery,
        prior_exposure=True,
    )
    repository.message = replace(
        repository.message,
        kind=OutboxKind.GATE_CANCEL,
        exposure_increasing=False,
    )
    sender = CancelSender(receipt)
    dispatcher = Dispatcher(
        repository=repository,
        authority=_Authority(),
        pre_send_guard=_Guard(),
        sender=sender,
        owner_id="cancel-worker",
        clock=lambda: NOW + timedelta(seconds=1),
    )

    outcome = await dispatcher.dispatch_once(capability=CAPABILITY)

    assert outcome is DispatchOutcome.ACKED
    assert repository.acknowledgements == 1
    assert sender.send_calls == (0 if recovery else 1)
    assert sender.reconcile_calls == (1 if recovery else 0)
