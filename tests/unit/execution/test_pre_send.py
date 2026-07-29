"""FR-012 pre-send envelope integrity and authoritative guard tests."""

from __future__ import annotations

import hashlib
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from money_pipe.domain.enums import MarketType, PositionDirection
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.execution.outbox import AuthorityEpochs
from money_pipe.execution.pre_send import (
    ManualPreSendEnvelope,
    ManualPreSendGuard,
    PreSendDecision,
    PreSendError,
    PreSendReason,
)
from money_pipe.risk.policy import ManualRiskPolicy, RiskRequest, RiskSnapshot
from money_pipe.risk.preview import (
    FuturesPreviewInputs,
    OrderPreview,
    PreviewContext,
    PreviewRequest,
    Quote,
    TradingEnvironment,
    TradingMode,
    build_preview,
)
from money_pipe.signals.models import CurrentPriceCondition

pytestmark = pytest.mark.unit

D = Decimal
ONE = D("1")
DEFAULT_BUDGET = D("400")
NOW = datetime(2026, 7, 17, 3, 0, tzinfo=UTC)
PAYLOAD_REF = "payload:018f1e2d-3c4b-7a69-b001-000000000001"
INTENT_ID = "018f1e2d-3c4b-7a69-b002-000000000001"
RESERVATION_ID = "018f1e2d-3c4b-7a69-b003-000000000001"


def _sha(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


AUTHORITY = AuthorityEpochs(_sha("pre-send-attestation"), 7, 11)
METADATA_HASH = _sha("spot-metadata-v1")
RISK_HASH = _sha("risk-state-v1")
ACCOUNT_HASH = _sha("account-state-v1")
HASHED_ACCOUNT = _sha("testnet-account")
RISK_POLICY_HASH = _sha("manual-v1-policy")
LIMIT_NAMES = (
    "aggregate_open_risk",
    "concurrent_manual_intents",
    "daily_loss",
    "drawdown",
    "futures_margin",
    "futures_notional",
    "leverage",
    "planned_loss",
    "spot_budget",
)
ZERO_LIMITS = tuple((name, D("0")) for name in LIMIT_NAMES)


def _preview(
    *,
    environment: TradingEnvironment = TradingEnvironment.TESTNET,
    live_locked: bool = True,
    market: MarketType = MarketType.SPOT,
    leverage: Decimal = ONE,
    budget: Decimal = DEFAULT_BUDGET,
    futures_execution_terms: FuturesExecutionTerms | None = None,
) -> OrderPreview:
    resolved_terms = (
        futures_execution_terms
        or FuturesExecutionTerms(
            symbol="SYN_USDT",
            metadata_hash=METADATA_HASH,
            quanto_multiplier=D("1"),
            contract_quantum=D("0.001"),
            contract_min=D("0.001"),
            contract_max=D("1000000"),
            price_tick=D("0.01"),
        )
        if market is MarketType.PERPETUAL
        else None
    )
    return build_preview(
        PreviewRequest(
            preview_id="018f1e2d-3c4b-7a69-b004-000000000001",
            environment=environment,
            mode=TradingMode.MANUAL,
            market=market,
            direction=PositionDirection.LONG,
            base_asset="SYN",
            symbol="SYN_USDT",
            masked_subaccount="bot-***-7f2a",
            live_locked=live_locked,
            live_epoch=AUTHORITY.live_epoch,
            risk_policy_version="MANUAL_V1",
            risk_policy_hash=RISK_POLICY_HASH,
            limit_utilization=ZERO_LIMITS,
            limit_remaining=ZERO_LIMITS,
            budget=budget,
            quantity_quantum=(
                resolved_terms.contract_quantum
                if resolved_terms is not None
                else D("0.001")
            ),
            price_tick=(
                resolved_terms.price_tick
                if resolved_terms is not None
                else D("0.01")
            ),
            quoted_entries=(D("100"), D("95")),
            targets=(D("110"),),
            stop_price=D("90"),
            leverage=leverage,
            fee_rate=D("0.001"),
            slippage_rate=D("0.001"),
            current_price_condition=CurrentPriceCondition.QUOTED_OR_CURRENT,
            quote=Quote(D("100"), D("99"), NOW),
            context=PreviewContext(METADATA_HASH, RISK_HASH, ACCOUNT_HASH),
            created_at=NOW,
            futures=(
                FuturesPreviewInputs(
                    maintenance_margin_rate=D("0.01"),
                    liquidation_price=D("60"),
                    mark_price=D("100"),
                    gap_stress_ratio=D("0.05"),
                    liquidation_buffer=D("0.10"),
                    funding_rate=D("0.001"),
                    trigger_basis="MARK_PRICE",
                )
                if market is MarketType.PERPETUAL
                else None
            ),
            futures_execution_terms=resolved_terms,
        )
    )


def _risk_snapshot(**changes: object) -> RiskSnapshot:
    values: dict[str, object] = {
        "aggregate_open_risk": D("0"),
        "spot_budget": D("0"),
        "futures_margin": D("0"),
        "futures_notional": D("0"),
        "manual_intents": 0,
        "external_or_orphaned": False,
        "daily_loss": D("0"),
        "drawdown": D("0"),
    }
    values.update(changes)
    return RiskSnapshot(**values)  # type: ignore[arg-type]


def _envelope(*, preview: OrderPreview | None = None) -> ManualPreSendEnvelope:
    bound_preview = preview or _preview()
    initial_equity = D("10000")
    initial_snapshot = _risk_snapshot()
    request = bound_preview.to_risk_request(equity=initial_equity)
    return ManualPreSendEnvelope.seal(
        payload_ref=PAYLOAD_REF,
        intent_id=INTENT_ID,
        reservation_id=RESERVATION_ID,
        authority=AUTHORITY,
        hashed_account=HASHED_ACCOUNT,
        preview=bound_preview,
        risk_request=request,
        initial_equity=initial_equity,
        initial_risk_snapshot=initial_snapshot,
    )


class PersistedPayloadStore:
    """Durable-store fake shared across reconstructed guard instances."""

    def __init__(self, envelopes: tuple[ManualPreSendEnvelope, ...]) -> None:
        self.persisted = {item.payload_ref: item for item in envelopes}
        self.loads: list[str] = []

    async def get(self, payload_ref: str) -> ManualPreSendEnvelope | None:
        self.loads.append(payload_ref)
        return self.persisted.get(payload_ref)


class AccountSnapshot:
    def __init__(
        self,
        *,
        environment: TradingEnvironment = TradingEnvironment.TESTNET,
        hashed_account: str = HASHED_ACCOUNT,
        live_locked: bool = True,
        authority: AuthorityEpochs = AUTHORITY,
        equity: Decimal | None = None,
        risk_policy_version: str = "MANUAL_V1",
        risk_policy_hash: str = RISK_POLICY_HASH,
        account_state_hash: str = ACCOUNT_HASH,
        risk_state_hash: str = RISK_HASH,
        risk_snapshot: RiskSnapshot | None = None,
    ) -> None:
        self.environment = environment
        self.hashed_account = hashed_account
        self.live_locked = live_locked
        self.authority = authority
        self.equity = equity if equity is not None else D("10000")
        self.risk_policy_version = risk_policy_version
        self.risk_policy_hash = risk_policy_hash
        self.account_state_hash = account_state_hash
        self.risk_state_hash = risk_state_hash
        self.risk_snapshot = risk_snapshot or _risk_snapshot()


class AccountReader:
    def __init__(self, value: AccountSnapshot) -> None:
        self.value = value

    async def load(self, *, symbol: str, market: MarketType) -> AccountSnapshot:
        assert (symbol, market) == ("SYN_USDT", MarketType.SPOT)
        return self.value


class MarketSnapshot:
    def __init__(
        self,
        *,
        market: MarketType = MarketType.SPOT,
        metadata_hash: str = METADATA_HASH,
        leverage: Decimal = ONE,
        quote: Quote | None = None,
    ) -> None:
        self.symbol = "SYN_USDT"
        self.base_asset = "SYN"
        self.market = market
        self.metadata_hash = metadata_hash
        self.leverage = leverage
        self.quote = quote or Quote(D("100"), D("99"), NOW)


class MarketReader:
    def __init__(self, value: MarketSnapshot) -> None:
        self.value = value

    async def select(self, *, symbol: str, market: MarketType) -> MarketSnapshot:
        assert (symbol, market) == ("SYN_USDT", MarketType.SPOT)
        return self.value


class ReservationValidator:
    def __init__(self, *, exists: bool = True, events: list[str] | None = None) -> None:
        self.exists = exists
        self.events = events
        self.calls: list[tuple[str, str, RiskRequest, RiskSnapshot]] = []

    async def validate(
        self,
        *,
        reservation_id: str,
        preview_id: str,
        request: RiskRequest,
        snapshot: RiskSnapshot,
    ) -> bool:
        if self.events is not None:
            self.events.append("reservation")
        self.calls.append((reservation_id, preview_id, request, snapshot))
        return self.exists


class SequencedAccountReader:
    def __init__(self, values: tuple[AccountSnapshot, ...], events: list[str]) -> None:
        self.values = list(values)
        self.events = events

    async def load(self, *, symbol: str, market: MarketType) -> AccountSnapshot:
        del symbol, market
        self.events.append("account")
        return self.values.pop(0)


class SequencedMarketReader:
    def __init__(self, values: tuple[MarketSnapshot, ...], events: list[str]) -> None:
        self.values = list(values)
        self.events = events

    async def select(self, *, symbol: str, market: MarketType) -> MarketSnapshot:
        del symbol, market
        self.events.append("market")
        return self.values.pop(0)


class MutableClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _guard(
    *,
    envelope: ManualPreSendEnvelope | None = None,
    store: PersistedPayloadStore | None = None,
    account: AccountSnapshot | None = None,
    market: MarketSnapshot | None = None,
    reservation: ReservationValidator | None = None,
    clock: MutableClock | None = None,
) -> tuple[ManualPreSendGuard, PersistedPayloadStore, ReservationValidator]:
    payload = envelope or _envelope()
    payload_store = store or PersistedPayloadStore((payload,))
    reservation_validator = reservation or ReservationValidator()
    guard = ManualPreSendGuard(
        payload_store=payload_store,
        account_reader=AccountReader(account or AccountSnapshot()),
        market_reader=MarketReader(market or MarketSnapshot()),
        risk_policy=ManualRiskPolicy(),
        reservation_validator=reservation_validator,
        clock=clock or MutableClock(),
    )
    return guard, payload_store, reservation_validator


async def _check(
    guard: ManualPreSendGuard,
    *,
    envelope: ManualPreSendEnvelope | None = None,
) -> PreSendDecision:
    payload = envelope or _envelope()
    return await guard.check(
        payload_ref=payload.payload_ref,
        intent_id=payload.intent_id,
        authority=payload.authority,
    )


def test_envelope_is_secret_free_frozen_and_deterministically_fingerprinted() -> None:
    first = _envelope()
    second = _envelope()

    assert first == second
    assert first.fingerprint == second.fingerprint
    assert first.fingerprint.startswith("sha256:")
    assert first.payload_hash.startswith("sha256:")
    first.verify(expected_payload_hash=first.payload_hash)
    assert first.initial_equity == D("10000")
    assert first.initial_risk_snapshot == _risk_snapshot()
    assert first.preview_hash == first.preview.preview_hash
    assert first.context_hash == first.preview.context_hash
    forbidden = {
        "raw_text",
        "api_key",
        "api_secret",
        "bot_token",
        "telegram_user_id",
        "telegram_chat_id",
    }
    assert forbidden.isdisjoint(field.name for field in fields(first))
    with pytest.raises(AttributeError):
        first.intent_id = INTENT_ID  # type: ignore[misc]


def test_canonical_bytes_round_trip_reconstructs_every_exact_value() -> None:
    envelope = _envelope()

    canonical = envelope.to_canonical_bytes()
    restored = ManualPreSendEnvelope.from_canonical_bytes(canonical)

    assert restored == envelope
    assert restored.to_canonical_bytes() == canonical
    assert restored.payload_hash == envelope.payload_hash
    assert restored.preview == envelope.preview
    assert restored.risk_request == envelope.risk_request
    assert restored.initial_risk_snapshot == envelope.initial_risk_snapshot

    noncanonical = canonical.replace(b'"base_asset":"SYN"', b'"base_asset": "SYN"')
    with pytest.raises(PreSendError) as malformed:
        ManualPreSendEnvelope.from_canonical_bytes(noncanonical)
    assert malformed.value.code == "canonical_envelope_required"


def test_envelope_round_trip_binds_exact_futures_execution_terms() -> None:
    preview = _preview(
        market=MarketType.PERPETUAL,
        leverage=D("2"),
        budget=D("100"),
    )
    envelope = _envelope(preview=preview)

    restored = ManualPreSendEnvelope.from_canonical_bytes(
        envelope.to_canonical_bytes()
    )

    assert restored.preview.futures_execution_terms == preview.futures_execution_terms
    assert restored.preview.venue_entry_quantities == preview.venue_entry_quantities
    assert (
        restored.preview.economic_base_entry_quantities
        == preview.economic_base_entry_quantities
    )
    assert restored.preview.venue_target_quantities == preview.venue_target_quantities
    assert (
        restored.preview.economic_base_target_quantities
        == preview.economic_base_target_quantities
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("quanto_multiplier", D("0.5")),
        ("contract_quantum", D("0.01")),
        ("contract_min", D("0.01")),
        ("contract_max", D("999999")),
    ],
)
def test_pre_send_rejects_execution_terms_drift_with_reused_preview_hash(
    field: str,
    value: Decimal,
) -> None:
    preview = _preview(
        market=MarketType.PERPETUAL,
        leverage=D("2"),
        budget=D("100"),
    )
    envelope = _envelope(preview=preview)
    terms = preview.futures_execution_terms
    assert terms is not None
    tampered_preview = replace(
        preview,
        futures_execution_terms=replace(terms, **{field: value}),
    )

    with pytest.raises(PreSendError, match="envelope_preview_mismatch"):
        replace(
            envelope,
            preview=tampered_preview,
            preview_hash=envelope.preview_hash,
        )


def test_envelope_rejects_fingerprint_or_context_tampering_with_safe_codes() -> None:
    envelope = _envelope()

    with pytest.raises(PreSendError) as fingerprint_error:
        replace(envelope, fingerprint=_sha("tampered-fingerprint"))
    assert fingerprint_error.value.code == "envelope_fingerprint_mismatch"

    with pytest.raises(PreSendError) as context_error:
        replace(envelope, metadata_hash=_sha("tampered-metadata"))
    assert context_error.value.code == "envelope_preview_mismatch"


async def test_reconstructed_guard_allows_from_persisted_payload_ref_only() -> None:
    persisted = _envelope()
    store = PersistedPayloadStore((persisted,))
    guard, _, reservation = _guard(store=store)

    decision = await _check(guard, envelope=persisted)

    assert decision.allowed
    assert decision.reason is PreSendReason.ALLOWED
    assert decision.fingerprint == persisted.fingerprint
    assert store.loads == [PAYLOAD_REF]
    assert reservation.calls[0][0:2] == (RESERVATION_ID, persisted.preview_id)


async def test_protection_guard_ignores_expired_entry_preview_and_risk_drift() -> None:
    envelope = _envelope()
    reservation = ReservationValidator()
    guard, _, _ = _guard(
        envelope=envelope,
        account=AccountSnapshot(
            authority=replace(AUTHORITY, risk_policy_epoch=12),
            risk_state_hash=_sha("risk-state-v2"),
            account_state_hash=_sha("account-state-v2"),
        ),
        reservation=reservation,
        clock=MutableClock(envelope.preview.expires_at + timedelta(seconds=1)),
    )

    decision = await guard.check_protection(
        payload_ref=envelope.payload_ref,
        intent_id=envelope.intent_id,
        authority=replace(AUTHORITY, risk_policy_epoch=12),
    )

    assert decision.allowed
    assert decision.reason is PreSendReason.ALLOWED
    assert decision.fingerprint == envelope.fingerprint
    assert reservation.calls == []


async def test_quote_older_than_two_seconds_fails_closed() -> None:
    clock = MutableClock(NOW + timedelta(seconds=2, microseconds=1))
    guard, _, _ = _guard(clock=clock)

    decision = await _check(guard)

    assert not decision.allowed
    assert decision.reason is PreSendReason.QUOTE_STALE


@pytest.mark.parametrize(
    ("best_ask", "reason"),
    [
        (D("100.5000"), PreSendReason.ALLOWED),
        (D("100.5001"), PreSendReason.ADVERSE_PRICE),
        (D("94"), PreSendReason.PRICE_LADDER_CROSSED),
    ],
)
async def test_guard_enforces_adverse_boundary_and_ladder(
    best_ask: Decimal,
    reason: PreSendReason,
) -> None:
    clock = MutableClock(NOW + timedelta(seconds=1))
    quote = Quote(best_ask, min(best_ask, D("99")), clock.now)
    guard, _, _ = _guard(market=MarketSnapshot(quote=quote), clock=clock)

    decision = await _check(guard)

    assert decision.allowed is (reason is PreSendReason.ALLOWED)
    assert decision.reason is reason


@pytest.mark.parametrize(
    ("account", "market", "reason"),
    [
        (
            AccountSnapshot(),
            MarketSnapshot(metadata_hash=_sha("metadata-v2")),
            PreSendReason.METADATA_CHANGED,
        ),
        (
            AccountSnapshot(risk_state_hash=_sha("risk-v2")),
            MarketSnapshot(),
            PreSendReason.RISK_STATE_CHANGED,
        ),
        (
            AccountSnapshot(account_state_hash=_sha("account-v2")),
            MarketSnapshot(),
            PreSendReason.ACCOUNT_STATE_CHANGED,
        ),
    ],
)
async def test_context_hash_changes_require_a_new_preview(
    account: AccountSnapshot,
    market: MarketSnapshot,
    reason: PreSendReason,
) -> None:
    guard, _, _ = _guard(account=account, market=market)

    decision = await _check(guard)

    assert not decision.allowed
    assert decision.reason is reason


async def test_current_hard_risk_rejection_fails_even_when_hash_adapter_is_stale() -> None:
    account = AccountSnapshot(risk_snapshot=_risk_snapshot(spot_budget=D("1000")))
    guard, _, reservation = _guard(account=account)

    decision = await _check(guard)

    assert not decision.allowed
    assert decision.reason is PreSendReason.RISK_REJECTED
    assert reservation.calls == []


async def test_missing_reservation_fails_after_exact_risk_request_revalidation() -> None:
    reservation = ReservationValidator(exists=False)
    guard, _, _ = _guard(reservation=reservation)

    decision = await _check(guard)

    assert not decision.allowed
    assert decision.reason is PreSendReason.RESERVATION_MISSING
    assert reservation.calls[0][2] == _envelope().risk_request


@pytest.mark.parametrize(
    ("account", "envelope", "reason"),
    [
        (
            AccountSnapshot(authority=replace(AUTHORITY, live_epoch=8)),
            _envelope(),
            PreSendReason.AUTHORITY_CHANGED,
        ),
        (
            AccountSnapshot(
                environment=TradingEnvironment.LIVE,
                live_locked=True,
            ),
            _envelope(preview=_preview(environment=TradingEnvironment.LIVE, live_locked=False)),
            PreSendReason.LIVE_LOCKED,
        ),
    ],
)
async def test_authority_or_live_lock_blocks_submission(
    account: AccountSnapshot,
    envelope: ManualPreSendEnvelope,
    reason: PreSendReason,
) -> None:
    guard, _, _ = _guard(envelope=envelope, account=account)

    decision = await _check(guard, envelope=envelope)

    assert not decision.allowed
    assert decision.reason is reason


async def test_missing_payload_and_port_failure_return_closed_reasons() -> None:
    empty_store = PersistedPayloadStore(())
    guard, _, _ = _guard(store=empty_store)

    missing = await _check(guard)

    assert not missing.allowed
    assert missing.reason is PreSendReason.PAYLOAD_NOT_FOUND

    class BrokenStore(PersistedPayloadStore):
        async def get(self, payload_ref: str) -> ManualPreSendEnvelope | None:
            del payload_ref
            raise OSError("synthetic-private-storage-detail")

    broken_guard, _, _ = _guard(store=BrokenStore(()))
    unavailable = await _check(broken_guard)
    assert not unavailable.allowed
    assert unavailable.reason is PreSendReason.PAYLOAD_UNAVAILABLE


@pytest.mark.parametrize(
    ("first_account", "final_account", "reason"),
    [
        (
            AccountSnapshot(),
            AccountSnapshot(authority=replace(AUTHORITY, live_epoch=8)),
            PreSendReason.AUTHORITY_CHANGED,
        ),
        (
            AccountSnapshot(
                environment=TradingEnvironment.LIVE,
                live_locked=False,
            ),
            AccountSnapshot(
                environment=TradingEnvironment.LIVE,
                live_locked=True,
            ),
            PreSendReason.LIVE_LOCKED,
        ),
    ],
)
async def test_account_change_during_reservation_wait_is_rechecked_before_allow(
    first_account: AccountSnapshot,
    final_account: AccountSnapshot,
    reason: PreSendReason,
) -> None:
    events: list[str] = []
    preview = _preview(
        environment=first_account.environment,
        live_locked=first_account.live_locked,
    )
    envelope = _envelope(preview=preview)
    reservation = ReservationValidator(events=events)
    guard = ManualPreSendGuard(
        payload_store=PersistedPayloadStore((envelope,)),
        account_reader=SequencedAccountReader((first_account, final_account), events),
        market_reader=SequencedMarketReader(
            (MarketSnapshot(), MarketSnapshot()),
            events,
        ),
        risk_policy=ManualRiskPolicy(),
        reservation_validator=reservation,
        clock=MutableClock(),
    )

    decision = await _check(guard, envelope=envelope)

    assert not decision.allowed
    assert decision.reason is reason
    assert events == ["account", "market", "reservation", "account", "market"]


async def test_leverage_change_during_reservation_wait_is_rechecked_before_allow() -> None:
    events: list[str] = []
    preview = _preview(market=MarketType.PERPETUAL, leverage=D("2"), budget=D("100"))
    envelope = _envelope(preview=preview)
    reservation = ReservationValidator(events=events)
    guard = ManualPreSendGuard(
        payload_store=PersistedPayloadStore((envelope,)),
        account_reader=SequencedAccountReader(
            (AccountSnapshot(), AccountSnapshot()),
            events,
        ),
        market_reader=SequencedMarketReader(
            (
                MarketSnapshot(market=MarketType.PERPETUAL, leverage=D("2")),
                MarketSnapshot(market=MarketType.PERPETUAL, leverage=D("3")),
            ),
            events,
        ),
        risk_policy=ManualRiskPolicy(),
        reservation_validator=reservation,
        clock=MutableClock(),
    )

    decision = await _check(guard, envelope=envelope)

    assert not decision.allowed
    assert decision.reason is PreSendReason.LEVERAGE_CHANGED
    assert events == ["account", "market", "reservation", "account", "market"]


async def test_quote_change_during_reservation_wait_uses_only_the_final_quote() -> None:
    events: list[str] = []
    envelope = _envelope()
    reservation = ReservationValidator(events=events)
    guard = ManualPreSendGuard(
        payload_store=PersistedPayloadStore((envelope,)),
        account_reader=SequencedAccountReader(
            (AccountSnapshot(), AccountSnapshot()),
            events,
        ),
        market_reader=SequencedMarketReader(
            (
                MarketSnapshot(),
                MarketSnapshot(quote=Quote(D("101"), D("99"), NOW)),
            ),
            events,
        ),
        risk_policy=ManualRiskPolicy(),
        reservation_validator=reservation,
        clock=MutableClock(),
    )

    decision = await _check(guard, envelope=envelope)

    assert not decision.allowed
    assert decision.reason is PreSendReason.ADVERSE_PRICE
    assert events == ["account", "market", "reservation", "account", "market"]
