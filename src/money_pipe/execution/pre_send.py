"""Secret-free manual pre-send envelopes and fail-closed validation ports."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, DecimalException, InvalidOperation
from enum import StrEnum
from typing import Protocol, Self, cast
from uuid import UUID

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.domain.enums import MarketType, PositionDirection, VenueQuantityUnit
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.quantity import FuturesExecutionTerms
from money_pipe.domain.values import canonical_decimal_text, ensure_utc
from money_pipe.execution.outbox import AuthorityEpochs
from money_pipe.risk.policy import ManualRiskPolicy, RiskRequest, RiskSnapshot
from money_pipe.risk.preview import (
    OrderPreview,
    PreviewContext,
    Quote,
    TradingEnvironment,
    TradingMode,
    adverse_price_exceeded,
    preview_price_ladder_valid,
    price_ladder_crossed,
    quote_validation_error,
)

_SCHEMA = "MANUAL_PRE_SEND_V1"
_PAYLOAD_REF = re.compile(
    r"[a-z][a-z0-9_]{1,31}:"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)


class PreSendError(SafeDomainError):
    """Reject an invalid envelope using only a stable, secret-safe code."""


class PreSendReason(StrEnum):
    """Closed pre-send outcomes; every unknown condition denies submission."""

    ALLOWED = "ALLOWED"
    INVALID_REQUEST = "INVALID_REQUEST"
    CLOCK_INVALID = "CLOCK_INVALID"
    PAYLOAD_UNAVAILABLE = "PAYLOAD_UNAVAILABLE"
    PAYLOAD_NOT_FOUND = "PAYLOAD_NOT_FOUND"
    ENVELOPE_INVALID = "ENVELOPE_INVALID"
    ENVELOPE_MISMATCH = "ENVELOPE_MISMATCH"
    PREVIEW_EXPIRED = "PREVIEW_EXPIRED"
    ACCOUNT_UNAVAILABLE = "ACCOUNT_UNAVAILABLE"
    MARKET_UNAVAILABLE = "MARKET_UNAVAILABLE"
    AUTHORITY_CHANGED = "AUTHORITY_CHANGED"
    LIVE_LOCKED = "LIVE_LOCKED"
    ACCOUNT_STATE_CHANGED = "ACCOUNT_STATE_CHANGED"
    METADATA_CHANGED = "METADATA_CHANGED"
    LEVERAGE_CHANGED = "LEVERAGE_CHANGED"
    RISK_STATE_CHANGED = "RISK_STATE_CHANGED"
    QUOTE_STALE = "QUOTE_STALE"
    QUOTE_INVALID = "QUOTE_INVALID"
    PRICE_LADDER_CROSSED = "PRICE_LADDER_CROSSED"
    ADVERSE_PRICE = "ADVERSE_PRICE"
    RISK_REJECTED = "RISK_REJECTED"
    RESERVATION_UNAVAILABLE = "RESERVATION_UNAVAILABLE"
    RESERVATION_MISSING = "RESERVATION_MISSING"


@dataclass(frozen=True, slots=True)
class PreSendDecision:
    """One secret-free, fail-closed decision immediately before submission."""

    allowed: bool
    reason: PreSendReason
    fingerprint: str | None = None
    checked_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool) or not isinstance(self.reason, PreSendReason):
            raise PreSendError("invalid_pre_send_decision")
        if self.allowed is not (self.reason is PreSendReason.ALLOWED):
            raise PreSendError("invalid_pre_send_decision")
        if self.fingerprint is not None and not _is_hash(self.fingerprint):
            raise PreSendError("invalid_pre_send_decision")
        if self.checked_at is not None:
            try:
                ensure_utc(self.checked_at)
            except TypeError, ValueError:
                raise PreSendError("invalid_pre_send_decision") from None


@dataclass(frozen=True, slots=True)
class ManualPreSendEnvelope:
    """Canonical complete input for restart-safe manual pre-send validation."""

    payload_ref: str
    intent_id: str
    reservation_id: str
    preview_id: str
    preview_hash: str
    context_hash: str
    metadata_hash: str
    risk_state_hash: str
    account_state_hash: str
    authority: AuthorityEpochs
    environment: TradingEnvironment
    market: MarketType
    direction: PositionDirection
    symbol: str
    base_asset: str
    hashed_account: str
    live_locked: bool
    risk_policy_version: str
    risk_policy_hash: str
    preview_quote: Quote
    preview: OrderPreview
    risk_request: RiskRequest
    initial_equity: Decimal
    initial_risk_snapshot: RiskSnapshot
    fingerprint: str

    def __post_init__(self) -> None:
        self._validate_content()
        if not _is_hash(self.fingerprint):
            raise PreSendError("canonical_fingerprint_required")
        if self.fingerprint != self._semantic_fingerprint():
            raise PreSendError("envelope_fingerprint_mismatch")

    @classmethod
    def seal(
        cls,
        *,
        payload_ref: str,
        intent_id: str,
        reservation_id: str,
        authority: AuthorityEpochs,
        hashed_account: str,
        preview: OrderPreview,
        risk_request: RiskRequest,
        initial_equity: Decimal,
        initial_risk_snapshot: RiskSnapshot,
    ) -> Self:
        """Derive duplicated bindings and seal the full immutable content."""
        if not isinstance(preview, OrderPreview):
            raise PreSendError("order_preview_required")
        content = {
            "payload_ref": payload_ref,
            "intent_id": intent_id,
            "reservation_id": reservation_id,
            "preview_id": preview.preview_id,
            "preview_hash": preview.preview_hash,
            "context_hash": preview.context_hash,
            "metadata_hash": preview.context.metadata_hash,
            "risk_state_hash": preview.context.risk_state_hash,
            "account_state_hash": preview.context.account_state_hash,
            "authority": authority,
            "environment": preview.environment,
            "market": preview.market,
            "direction": preview.direction,
            "symbol": preview.symbol,
            "base_asset": preview.base_asset,
            "hashed_account": hashed_account,
            "live_locked": preview.live_locked,
            "risk_policy_version": preview.risk_policy_version,
            "risk_policy_hash": preview.risk_policy_hash,
            "preview_quote": preview.quote,
            "preview": preview,
            "risk_request": risk_request,
            "initial_equity": initial_equity,
            "initial_risk_snapshot": initial_risk_snapshot,
        }
        unsealed = cls.__new__(cls)
        for name, value in content.items():
            object.__setattr__(unsealed, name, value)
        fingerprint = unsealed._semantic_fingerprint()
        return cls(**content, fingerprint=fingerprint)  # type: ignore[arg-type]

    @property
    def payload_hash(self) -> str:
        """Hash the exact canonical persisted bytes, including the fingerprint."""
        return _sha256_bytes(self.to_canonical_bytes())

    def verify(self, *, expected_payload_hash: str | None = None) -> None:
        """Revalidate semantic integrity and, optionally, the persisted byte hash."""
        self._validate_content()
        if self.fingerprint != self._semantic_fingerprint():
            raise PreSendError("envelope_fingerprint_mismatch")
        if expected_payload_hash is not None:
            if not _is_hash(expected_payload_hash):
                raise PreSendError("canonical_payload_hash_required")
            if self.payload_hash != expected_payload_hash:
                raise PreSendError("payload_hash_mismatch")

    def to_canonical_bytes(self) -> bytes:
        """Return deterministic UTF-8 JSON that contains every reconstructable value."""
        self.verify()
        return _canonical_json(self._canonical_mapping(include_fingerprint=True))

    @classmethod
    def from_canonical_bytes(cls, value: bytes) -> Self:
        """Strictly reconstruct only the unique canonical byte representation."""
        try:
            if type(value) is not bytes:
                raise TypeError
            parsed = json.loads(value.decode("utf-8"))
            data = _mapping(parsed)
            _exact_keys(data, _ENVELOPE_KEYS)
            if _text(data, "schema") != _SCHEMA:
                raise ValueError
            envelope = cls(
                payload_ref=_text(data, "payload_ref"),
                intent_id=_text(data, "intent_id"),
                reservation_id=_text(data, "reservation_id"),
                preview_id=_text(data, "preview_id"),
                preview_hash=_text(data, "preview_hash"),
                context_hash=_text(data, "context_hash"),
                metadata_hash=_text(data, "metadata_hash"),
                risk_state_hash=_text(data, "risk_state_hash"),
                account_state_hash=_text(data, "account_state_hash"),
                authority=_authority_from_mapping(_mapping(data["authority"])),
                environment=TradingEnvironment(_text(data, "environment")),
                market=MarketType(_text(data, "market")),
                direction=PositionDirection(_text(data, "direction")),
                symbol=_text(data, "symbol"),
                base_asset=_text(data, "base_asset"),
                hashed_account=_text(data, "hashed_account"),
                live_locked=_bool(data, "live_locked"),
                risk_policy_version=_text(data, "risk_policy_version"),
                risk_policy_hash=_text(data, "risk_policy_hash"),
                preview_quote=_quote_from_mapping(_mapping(data["preview_quote"])),
                preview=_preview_from_mapping(_mapping(data["preview"])),
                risk_request=_risk_request_from_mapping(_mapping(data["risk_request"])),
                initial_equity=_decimal_at(data, "initial_equity"),
                initial_risk_snapshot=_risk_snapshot_from_mapping(
                    _mapping(data["initial_risk_snapshot"])
                ),
                fingerprint=_text(data, "fingerprint"),
            )
            if envelope.to_canonical_bytes() != value:
                raise ValueError
            return envelope
        except Exception:
            raise PreSendError("canonical_envelope_required") from None

    def _validate_content(self) -> None:
        if not _is_payload_ref(self.payload_ref):
            raise PreSendError("canonical_payload_ref_required")
        for value in (self.intent_id, self.reservation_id, self.preview_id):
            if not _is_uuid(value):
                raise PreSendError("canonical_identifier_required")
        hashes = (
            self.preview_hash,
            self.context_hash,
            self.metadata_hash,
            self.risk_state_hash,
            self.account_state_hash,
            self.hashed_account,
            self.risk_policy_hash,
        )
        if any(not _is_hash(value) for value in hashes):
            raise PreSendError("canonical_hash_required")
        if not isinstance(self.authority, AuthorityEpochs):
            raise PreSendError("authority_required")
        if not isinstance(self.preview, OrderPreview) or not isinstance(self.preview_quote, Quote):
            raise PreSendError("order_preview_required")
        if not isinstance(self.risk_request, RiskRequest) or not isinstance(
            self.initial_risk_snapshot, RiskSnapshot
        ):
            raise PreSendError("risk_input_required")
        if not _positive_decimal(self.initial_equity):
            raise PreSendError("positive_initial_equity_required")
        if self.preview.mode is not TradingMode.MANUAL:
            raise PreSendError("manual_preview_required")
        if self.risk_policy_version != "MANUAL_V1":
            raise PreSendError("manual_v1_policy_required")
        preview_bindings = (
            self.preview_id == self.preview.preview_id,
            self.preview_hash == self.preview.preview_hash,
            self.context_hash == self.preview.context_hash,
            self.metadata_hash == self.preview.context.metadata_hash,
            self.risk_state_hash == self.preview.context.risk_state_hash,
            self.account_state_hash == self.preview.context.account_state_hash,
            self.environment is self.preview.environment,
            self.market is self.preview.market,
            self.direction is self.preview.direction,
            self.symbol == self.preview.symbol,
            self.base_asset == self.preview.base_asset,
            self.live_locked is self.preview.live_locked,
            self.risk_policy_version == self.preview.risk_policy_version,
            self.risk_policy_hash == self.preview.risk_policy_hash,
            self.preview_quote == self.preview.quote,
            self.authority.live_epoch == self.preview.live_epoch,
        )
        if not all(preview_bindings):
            raise PreSendError("envelope_preview_mismatch")
        expected_request = self.preview.to_risk_request(equity=self.initial_equity)
        if self.risk_request != expected_request:
            raise PreSendError("envelope_risk_request_mismatch")
        if not ManualRiskPolicy().evaluate(self.risk_request, self.initial_risk_snapshot).allowed:
            raise PreSendError("envelope_initial_risk_rejected")

    def _semantic_fingerprint(self) -> str:
        return _sha256_bytes(_canonical_json(self._canonical_mapping(include_fingerprint=False)))

    def _canonical_mapping(self, *, include_fingerprint: bool) -> dict[str, object]:
        result: dict[str, object] = {
            "schema": _SCHEMA,
            "payload_ref": self.payload_ref,
            "intent_id": self.intent_id,
            "reservation_id": self.reservation_id,
            "preview_id": self.preview_id,
            "preview_hash": self.preview_hash,
            "context_hash": self.context_hash,
            "metadata_hash": self.metadata_hash,
            "risk_state_hash": self.risk_state_hash,
            "account_state_hash": self.account_state_hash,
            "authority": _authority_mapping(self.authority),
            "environment": self.environment.value,
            "market": self.market.value,
            "direction": self.direction.value,
            "symbol": self.symbol,
            "base_asset": self.base_asset,
            "hashed_account": self.hashed_account,
            "live_locked": self.live_locked,
            "risk_policy_version": self.risk_policy_version,
            "risk_policy_hash": self.risk_policy_hash,
            "preview_quote": _quote_mapping(self.preview_quote),
            "preview": _preview_mapping(self.preview),
            "risk_request": _risk_request_mapping(self.risk_request),
            "initial_equity": _decimal_text(self.initial_equity),
            "initial_risk_snapshot": _risk_snapshot_mapping(self.initial_risk_snapshot),
        }
        if include_fingerprint:
            result["fingerprint"] = self.fingerprint
        return result


class PreSendPayloadStore(Protocol):
    """Durable payload lookup used after process restarts."""

    async def get(self, payload_ref: str) -> ManualPreSendEnvelope | None: ...


class PreSendAccountSnapshot(Protocol):
    """Authoritative account and risk state read under the execution adapter."""

    environment: TradingEnvironment
    hashed_account: str
    live_locked: bool
    authority: AuthorityEpochs
    equity: Decimal
    risk_policy_version: str
    risk_policy_hash: str
    account_state_hash: str
    risk_state_hash: str
    risk_snapshot: RiskSnapshot


class PreSendAccountReader(Protocol):
    """Read the current account context for one market symbol."""

    async def load(self, *, symbol: str, market: MarketType) -> PreSendAccountSnapshot: ...


class PreSendMarketSnapshot(Protocol):
    """Fresh market metadata and quote selected from one authoritative read."""

    symbol: str
    base_asset: str
    market: MarketType
    metadata_hash: str
    leverage: Decimal
    quote: Quote


class PreSendMarketReader(Protocol):
    """Read current metadata and the best executable quote."""

    async def select(self, *, symbol: str, market: MarketType) -> PreSendMarketSnapshot: ...


class PreSendReservationValidator(Protocol):
    """Validate the still-active durable reservation under the caller's UoW."""

    async def validate(
        self,
        *,
        reservation_id: str,
        preview_id: str,
        request: RiskRequest,
        snapshot: RiskSnapshot,
    ) -> bool: ...


class ManualPreSendGuard:
    """Re-read authoritative state and deny every unsafe or unavailable send."""

    def __init__(
        self,
        *,
        payload_store: PreSendPayloadStore,
        account_reader: PreSendAccountReader,
        market_reader: PreSendMarketReader,
        risk_policy: ManualRiskPolicy,
        reservation_validator: PreSendReservationValidator,
        clock: Callable[[], datetime],
    ) -> None:
        self._payload_store = payload_store
        self._account_reader = account_reader
        self._market_reader = market_reader
        self._risk_policy = risk_policy
        self._reservation_validator = reservation_validator
        self._clock = clock

    async def check(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision:
        """Return the closed decision immediately before an external order call."""
        if (
            not _is_payload_ref(payload_ref)
            or not _is_uuid(intent_id)
            or not isinstance(authority, AuthorityEpochs)
        ):
            return _denied(PreSendReason.INVALID_REQUEST)
        initial_now = self._read_clock()
        if initial_now is None:
            return _denied(PreSendReason.CLOCK_INVALID)
        try:
            stored: object = await self._payload_store.get(payload_ref)
        except Exception:
            return _denied(PreSendReason.PAYLOAD_UNAVAILABLE, checked_at=initial_now)
        if stored is None:
            return _denied(PreSendReason.PAYLOAD_NOT_FOUND, checked_at=initial_now)
        if not isinstance(stored, ManualPreSendEnvelope):
            return _denied(PreSendReason.ENVELOPE_INVALID, checked_at=initial_now)
        envelope = stored
        try:
            envelope.verify()
        except Exception:
            return _denied(PreSendReason.ENVELOPE_INVALID, checked_at=initial_now)
        if (
            envelope.payload_ref != payload_ref
            or envelope.intent_id != intent_id
            or envelope.authority != authority
        ):
            return _denied(
                PreSendReason.ENVELOPE_MISMATCH,
                envelope=envelope,
                checked_at=initial_now,
            )
        try:
            account = await self._account_reader.load(
                symbol=envelope.symbol,
                market=envelope.market,
            )
        except Exception:
            return _denied(
                PreSendReason.ACCOUNT_UNAVAILABLE,
                envelope=envelope,
                checked_at=initial_now,
            )
        try:
            market = await self._market_reader.select(
                symbol=envelope.symbol,
                market=envelope.market,
            )
        except Exception:
            return _denied(
                PreSendReason.MARKET_UNAVAILABLE,
                envelope=envelope,
                checked_at=initial_now,
            )
        now = self._read_clock()
        if now is None:
            return _denied(PreSendReason.CLOCK_INVALID, envelope=envelope)
        if now >= envelope.preview.expires_at:
            return _denied(PreSendReason.PREVIEW_EXPIRED, envelope=envelope, checked_at=now)
        account_reason = _account_rejection(envelope, account, authority)
        if account_reason is not None:
            return _denied(account_reason, envelope=envelope, checked_at=now)
        market_reason = _market_rejection(envelope, market)
        if market_reason is not None:
            return _denied(market_reason, envelope=envelope, checked_at=now)
        try:
            quote = market.quote
            quote_error = quote_validation_error(
                quote,
                now,
                not_before=envelope.preview_quote.captured_at,
            )
        except Exception:
            return _denied(PreSendReason.QUOTE_INVALID, envelope=envelope, checked_at=now)
        if quote_error == "quote_stale":
            return _denied(PreSendReason.QUOTE_STALE, envelope=envelope, checked_at=now)
        if quote_error is not None:
            return _denied(PreSendReason.QUOTE_INVALID, envelope=envelope, checked_at=now)
        try:
            ladder_crossed = not preview_price_ladder_valid(
                envelope.preview
            ) or price_ladder_crossed(envelope.preview, quote)
            adverse = adverse_price_exceeded(envelope.preview, quote)
        except Exception:
            return _denied(PreSendReason.QUOTE_INVALID, envelope=envelope, checked_at=now)
        if ladder_crossed:
            return _denied(
                PreSendReason.PRICE_LADDER_CROSSED,
                envelope=envelope,
                checked_at=now,
            )
        if adverse:
            return _denied(PreSendReason.ADVERSE_PRICE, envelope=envelope, checked_at=now)
        try:
            current_request = envelope.preview.to_risk_request(equity=account.equity)
            risk_decision = self._risk_policy.evaluate(current_request, account.risk_snapshot)
        except Exception:
            return _denied(PreSendReason.RISK_REJECTED, envelope=envelope, checked_at=now)
        if not risk_decision.allowed:
            return _denied(PreSendReason.RISK_REJECTED, envelope=envelope, checked_at=now)
        try:
            reservation_exists = await self._reservation_validator.validate(
                reservation_id=envelope.reservation_id,
                preview_id=envelope.preview_id,
                request=current_request,
                snapshot=account.risk_snapshot,
            )
        except Exception:
            return _denied(
                PreSendReason.RESERVATION_UNAVAILABLE,
                envelope=envelope,
                checked_at=now,
            )
        if reservation_exists is not True:
            return _denied(
                PreSendReason.RESERVATION_MISSING,
                envelope=envelope,
                checked_at=now,
            )
        try:
            final_account = await self._account_reader.load(
                symbol=envelope.symbol,
                market=envelope.market,
            )
        except Exception:
            return _denied(
                PreSendReason.ACCOUNT_UNAVAILABLE,
                envelope=envelope,
                checked_at=now,
            )
        try:
            final_market = await self._market_reader.select(
                symbol=envelope.symbol,
                market=envelope.market,
            )
        except Exception:
            return _denied(
                PreSendReason.MARKET_UNAVAILABLE,
                envelope=envelope,
                checked_at=now,
            )
        final_now = self._read_clock()
        if final_now is None:
            return _denied(PreSendReason.CLOCK_INVALID, envelope=envelope)
        if final_now >= envelope.preview.expires_at:
            return _denied(
                PreSendReason.PREVIEW_EXPIRED,
                envelope=envelope,
                checked_at=final_now,
            )
        final_account_reason = _account_rejection(envelope, final_account, authority)
        if final_account_reason is not None:
            return _denied(
                final_account_reason,
                envelope=envelope,
                checked_at=final_now,
            )
        final_market_reason = _market_rejection(envelope, final_market)
        if final_market_reason is not None:
            return _denied(
                final_market_reason,
                envelope=envelope,
                checked_at=final_now,
            )
        try:
            if (
                final_account.equity != account.equity
                or final_account.risk_snapshot != account.risk_snapshot
            ):
                return _denied(
                    PreSendReason.RISK_STATE_CHANGED,
                    envelope=envelope,
                    checked_at=final_now,
                )
            final_request = envelope.preview.to_risk_request(equity=final_account.equity)
            final_risk_decision = self._risk_policy.evaluate(
                final_request,
                final_account.risk_snapshot,
            )
        except Exception:
            return _denied(
                PreSendReason.RISK_REJECTED,
                envelope=envelope,
                checked_at=final_now,
            )
        if not final_risk_decision.allowed:
            return _denied(
                PreSendReason.RISK_REJECTED,
                envelope=envelope,
                checked_at=final_now,
            )
        try:
            final_quote = final_market.quote
            final_quote_error = quote_validation_error(
                final_quote,
                final_now,
                not_before=envelope.preview_quote.captured_at,
            )
        except Exception:
            return _denied(
                PreSendReason.QUOTE_INVALID,
                envelope=envelope,
                checked_at=final_now,
            )
        if final_quote_error == "quote_stale":
            return _denied(PreSendReason.QUOTE_STALE, envelope=envelope, checked_at=final_now)
        if final_quote_error is not None:
            return _denied(PreSendReason.QUOTE_INVALID, envelope=envelope, checked_at=final_now)
        try:
            final_ladder_crossed = not preview_price_ladder_valid(
                envelope.preview
            ) or price_ladder_crossed(envelope.preview, final_quote)
            final_adverse = adverse_price_exceeded(envelope.preview, final_quote)
        except Exception:
            return _denied(
                PreSendReason.QUOTE_INVALID,
                envelope=envelope,
                checked_at=final_now,
            )
        if final_ladder_crossed:
            return _denied(
                PreSendReason.PRICE_LADDER_CROSSED,
                envelope=envelope,
                checked_at=final_now,
            )
        if final_adverse:
            return _denied(
                PreSendReason.ADVERSE_PRICE,
                envelope=envelope,
                checked_at=final_now,
            )
        return PreSendDecision(
            True,
            PreSendReason.ALLOWED,
            envelope.fingerprint,
            final_now,
        )

    async def check_protection(
        self,
        *,
        payload_ref: str,
        intent_id: str,
        authority: AuthorityEpochs,
    ) -> PreSendDecision:
        """Validate durable ownership binding without reusing entry-preview gates."""
        if (
            not _is_payload_ref(payload_ref)
            or not _is_uuid(intent_id)
            or not isinstance(authority, AuthorityEpochs)
        ):
            return _denied(PreSendReason.INVALID_REQUEST)
        now = self._read_clock()
        if now is None:
            return _denied(PreSendReason.CLOCK_INVALID)
        try:
            stored: object = await self._payload_store.get(payload_ref)
        except Exception:
            return _denied(PreSendReason.PAYLOAD_UNAVAILABLE, checked_at=now)
        if stored is None:
            return _denied(PreSendReason.PAYLOAD_NOT_FOUND, checked_at=now)
        if not isinstance(stored, ManualPreSendEnvelope):
            return _denied(PreSendReason.ENVELOPE_INVALID, checked_at=now)
        envelope = stored
        try:
            envelope.verify()
        except Exception:
            return _denied(PreSendReason.ENVELOPE_INVALID, checked_at=now)
        if envelope.payload_ref != payload_ref or envelope.intent_id != intent_id:
            return _denied(
                PreSendReason.ENVELOPE_MISMATCH,
                envelope=envelope,
                checked_at=now,
            )
        try:
            account = await self._account_reader.load(
                symbol=envelope.symbol,
                market=envelope.market,
            )
            account_matches = (
                account.environment is envelope.environment
                and account.hashed_account == envelope.hashed_account
            )
        except Exception:
            return _denied(
                PreSendReason.ACCOUNT_UNAVAILABLE,
                envelope=envelope,
                checked_at=now,
            )
        if not account_matches:
            return _denied(
                PreSendReason.ACCOUNT_STATE_CHANGED,
                envelope=envelope,
                checked_at=now,
            )
        return PreSendDecision(
            True,
            PreSendReason.ALLOWED,
            envelope.fingerprint,
            now,
        )

    def _read_clock(self) -> datetime | None:
        try:
            value = self._clock()
            ensure_utc(value)
        except Exception:
            return None
        return value


def _account_rejection(
    envelope: ManualPreSendEnvelope,
    account: PreSendAccountSnapshot,
    expected_authority: AuthorityEpochs,
) -> PreSendReason | None:
    try:
        if account.authority != expected_authority or account.authority != envelope.authority:
            return PreSendReason.AUTHORITY_CHANGED
        if account.environment is TradingEnvironment.LIVE and account.live_locked:
            return PreSendReason.LIVE_LOCKED
        if (
            account.environment is not envelope.environment
            or account.hashed_account != envelope.hashed_account
            or account.live_locked is not envelope.live_locked
            or account.risk_policy_version != envelope.risk_policy_version
            or account.risk_policy_hash != envelope.risk_policy_hash
        ):
            return PreSendReason.ACCOUNT_STATE_CHANGED
        if account.risk_state_hash != envelope.risk_state_hash:
            return PreSendReason.RISK_STATE_CHANGED
        if account.account_state_hash != envelope.account_state_hash:
            return PreSendReason.ACCOUNT_STATE_CHANGED
    except Exception:
        return PreSendReason.ACCOUNT_UNAVAILABLE
    return None


def _market_rejection(
    envelope: ManualPreSendEnvelope,
    market: PreSendMarketSnapshot,
) -> PreSendReason | None:
    try:
        if (
            market.symbol != envelope.symbol
            or market.base_asset != envelope.base_asset
            or market.market is not envelope.market
            or market.metadata_hash != envelope.metadata_hash
        ):
            return PreSendReason.METADATA_CHANGED
        if market.leverage != envelope.preview.leverage:
            return PreSendReason.LEVERAGE_CHANGED
    except Exception:
        return PreSendReason.MARKET_UNAVAILABLE
    return None


def _denied(
    reason: PreSendReason,
    *,
    envelope: ManualPreSendEnvelope | None = None,
    checked_at: datetime | None = None,
) -> PreSendDecision:
    return PreSendDecision(
        False,
        reason,
        envelope.fingerprint if envelope is not None else None,
        checked_at,
    )


def _authority_mapping(value: AuthorityEpochs) -> dict[str, object]:
    return {
        "execution_attestation_id": value.execution_attestation_id,
        "live_epoch": value.live_epoch,
        "risk_policy_epoch": value.risk_policy_epoch,
    }


def _authority_from_mapping(value: Mapping[str, object]) -> AuthorityEpochs:
    _exact_keys(
        value,
        {"execution_attestation_id", "live_epoch", "risk_policy_epoch"},
    )
    return AuthorityEpochs(
        execution_attestation_id=_text(value, "execution_attestation_id"),
        live_epoch=_int(value, "live_epoch"),
        risk_policy_epoch=_int(value, "risk_policy_epoch"),
    )


def _quote_mapping(value: Quote) -> dict[str, object]:
    return {
        "best_ask": _decimal_text(value.best_ask),
        "best_bid": _decimal_text(value.best_bid),
        "captured_at": _timestamp(value.captured_at),
    }


def _quote_from_mapping(value: Mapping[str, object]) -> Quote:
    _exact_keys(value, {"best_ask", "best_bid", "captured_at"})
    return Quote(
        best_ask=_decimal_at(value, "best_ask"),
        best_bid=_decimal_at(value, "best_bid"),
        captured_at=_datetime_at(value, "captured_at"),
    )


def _context_mapping(value: PreviewContext) -> dict[str, object]:
    return {
        "metadata_hash": value.metadata_hash,
        "risk_state_hash": value.risk_state_hash,
        "account_state_hash": value.account_state_hash,
    }


def _context_from_mapping(value: Mapping[str, object]) -> PreviewContext:
    _exact_keys(value, {"metadata_hash", "risk_state_hash", "account_state_hash"})
    return PreviewContext(
        metadata_hash=_text(value, "metadata_hash"),
        risk_state_hash=_text(value, "risk_state_hash"),
        account_state_hash=_text(value, "account_state_hash"),
    )


def _limit_view_mapping(value: tuple[tuple[str, Decimal], ...]) -> list[object]:
    return [{"name": name, "value": _decimal_text(amount)} for name, amount in value]


def _limit_view_from_value(value: object) -> tuple[tuple[str, Decimal], ...]:
    result: list[tuple[str, Decimal]] = []
    for item in _sequence(value):
        mapped = _mapping(item)
        _exact_keys(mapped, {"name", "value"})
        result.append((_text(mapped, "name"), _decimal_at(mapped, "value")))
    return tuple(result)


def _decimal_sequence(value: Sequence[Decimal]) -> list[str]:
    return [_decimal_text(item) for item in value]


def _decimal_tuple(value: object) -> tuple[Decimal, ...]:
    return tuple(_decimal_value(item) for item in _sequence(value))


def _futures_execution_terms_mapping(
    value: FuturesExecutionTerms | None,
) -> dict[str, str] | None:
    if value is None:
        return None
    return {
        "symbol": value.symbol,
        "metadata_hash": value.metadata_hash,
        "quanto_multiplier": _decimal_text(value.quanto_multiplier),
        "contract_quantum": _decimal_text(value.contract_quantum),
        "contract_min": _decimal_text(value.contract_min),
        "contract_max": _decimal_text(value.contract_max),
        "price_tick": _decimal_text(value.price_tick),
    }


def _futures_execution_terms_from_value(
    value: object,
) -> FuturesExecutionTerms | None:
    if value is None:
        return None
    mapped = _mapping(value)
    _exact_keys(
        mapped,
        {
            "symbol",
            "metadata_hash",
            "quanto_multiplier",
            "contract_quantum",
            "contract_min",
            "contract_max",
            "price_tick",
        },
    )
    return FuturesExecutionTerms(
        symbol=_text(mapped, "symbol"),
        metadata_hash=_text(mapped, "metadata_hash"),
        quanto_multiplier=_decimal_at(mapped, "quanto_multiplier"),
        contract_quantum=_decimal_at(mapped, "contract_quantum"),
        contract_min=_decimal_at(mapped, "contract_min"),
        contract_max=_decimal_at(mapped, "contract_max"),
        price_tick=_decimal_at(mapped, "price_tick"),
    )


def _preview_mapping(value: OrderPreview) -> dict[str, object]:
    return {
        "preview_id": value.preview_id,
        "environment": value.environment.value,
        "mode": value.mode.value,
        "market": value.market.value,
        "direction": value.direction.value,
        "base_asset": value.base_asset,
        "symbol": value.symbol,
        "masked_subaccount": value.masked_subaccount,
        "live_locked": value.live_locked,
        "live_epoch": value.live_epoch,
        "risk_policy_version": value.risk_policy_version,
        "risk_policy_hash": value.risk_policy_hash,
        "limit_utilization": _limit_view_mapping(value.limit_utilization),
        "limit_remaining": _limit_view_mapping(value.limit_remaining),
        "budget": _decimal_text(value.budget),
        "quantity_quantum": _decimal_text(value.quantity_quantum),
        "price_tick": _decimal_text(value.price_tick),
        "effective_entries": _decimal_sequence(value.effective_entries),
        "entry_amounts": _decimal_sequence(value.entry_amounts),
        "entry_quantities": _decimal_sequence(value.entry_quantities),
        "venue_quantity_unit": value.venue_quantity_unit.value,
        "venue_quantity_quantum": _decimal_text(value.venue_quantity_quantum),
        "venue_entry_quantities": _decimal_sequence(value.venue_entry_quantities),
        "economic_base_entry_quantities": _decimal_sequence(
            value.economic_base_entry_quantities
        ),
        "targets": _decimal_sequence(value.targets),
        "target_quantities": _decimal_sequence(value.target_quantities),
        "venue_target_quantities": _decimal_sequence(value.venue_target_quantities),
        "economic_base_target_quantities": _decimal_sequence(
            value.economic_base_target_quantities
        ),
        "futures_execution_terms": _futures_execution_terms_mapping(
            value.futures_execution_terms
        ),
        "quantity_residual_notional": _decimal_text(value.quantity_residual_notional),
        "stop_price": _decimal_text(value.stop_price),
        "quote": _quote_mapping(value.quote),
        "context": _context_mapping(value.context),
        "created_at": _timestamp(value.created_at),
        "expires_at": _timestamp(value.expires_at),
        "estimated_fee": _decimal_text(value.estimated_fee),
        "estimated_slippage": _decimal_text(value.estimated_slippage),
        "estimated_funding": _decimal_text(value.estimated_funding),
        "planned_loss": _decimal_text(value.planned_loss),
        "gap_stressed_loss": _decimal_text(value.gap_stressed_loss),
        "leverage": _decimal_text(value.leverage),
        "notional": _decimal_text(value.notional),
        "futures_margin": _optional_decimal_text(value.futures_margin),
        "futures_maintenance_margin": _optional_decimal_text(value.futures_maintenance_margin),
        "liquidation_distance": _optional_decimal_text(value.liquidation_distance),
        "liquidation_price": _optional_decimal_text(value.liquidation_price),
        "mark_price": _optional_decimal_text(value.mark_price),
        "liquidation_buffer": _decimal_text(value.liquidation_buffer),
        "trigger_basis": value.trigger_basis,
    }


_PREVIEW_KEYS = {
    "preview_id",
    "environment",
    "mode",
    "market",
    "direction",
    "base_asset",
    "symbol",
    "masked_subaccount",
    "live_locked",
    "live_epoch",
    "risk_policy_version",
    "risk_policy_hash",
    "limit_utilization",
    "limit_remaining",
    "budget",
    "quantity_quantum",
    "price_tick",
    "effective_entries",
    "entry_amounts",
    "entry_quantities",
    "venue_quantity_unit",
    "venue_quantity_quantum",
    "venue_entry_quantities",
    "economic_base_entry_quantities",
    "targets",
    "target_quantities",
    "venue_target_quantities",
    "economic_base_target_quantities",
    "futures_execution_terms",
    "quantity_residual_notional",
    "stop_price",
    "quote",
    "context",
    "created_at",
    "expires_at",
    "estimated_fee",
    "estimated_slippage",
    "estimated_funding",
    "planned_loss",
    "gap_stressed_loss",
    "leverage",
    "notional",
    "futures_margin",
    "futures_maintenance_margin",
    "liquidation_distance",
    "liquidation_price",
    "mark_price",
    "liquidation_buffer",
    "trigger_basis",
}


def _preview_from_mapping(value: Mapping[str, object]) -> OrderPreview:
    _exact_keys(value, _PREVIEW_KEYS)
    economic_base_entry_quantities = _decimal_tuple(
        value["economic_base_entry_quantities"]
    )
    economic_base_target_quantities = _decimal_tuple(
        value["economic_base_target_quantities"]
    )
    if (
        _decimal_tuple(value["entry_quantities"]) != economic_base_entry_quantities
        or _decimal_tuple(value["target_quantities"])
        != economic_base_target_quantities
    ):
        raise ValueError
    return OrderPreview(
        preview_id=_text(value, "preview_id"),
        environment=TradingEnvironment(_text(value, "environment")),
        mode=TradingMode(_text(value, "mode")),
        market=MarketType(_text(value, "market")),
        direction=PositionDirection(_text(value, "direction")),
        base_asset=_text(value, "base_asset"),
        symbol=_text(value, "symbol"),
        masked_subaccount=_text(value, "masked_subaccount"),
        live_locked=_bool(value, "live_locked"),
        live_epoch=_int(value, "live_epoch"),
        risk_policy_version=_text(value, "risk_policy_version"),
        risk_policy_hash=_text(value, "risk_policy_hash"),
        limit_utilization=_limit_view_from_value(value["limit_utilization"]),
        limit_remaining=_limit_view_from_value(value["limit_remaining"]),
        budget=_decimal_at(value, "budget"),
        quantity_quantum=_decimal_at(value, "quantity_quantum"),
        price_tick=_decimal_at(value, "price_tick"),
        effective_entries=_decimal_tuple(value["effective_entries"]),
        entry_amounts=_decimal_tuple(value["entry_amounts"]),
        venue_quantity_unit=VenueQuantityUnit(_text(value, "venue_quantity_unit")),
        venue_quantity_quantum=_decimal_at(value, "venue_quantity_quantum"),
        venue_entry_quantities=_decimal_tuple(value["venue_entry_quantities"]),
        economic_base_entry_quantities=economic_base_entry_quantities,
        targets=_decimal_tuple(value["targets"]),
        venue_target_quantities=_decimal_tuple(value["venue_target_quantities"]),
        economic_base_target_quantities=economic_base_target_quantities,
        futures_execution_terms=_futures_execution_terms_from_value(
            value["futures_execution_terms"]
        ),
        quantity_residual_notional=_decimal_at(value, "quantity_residual_notional"),
        stop_price=_decimal_at(value, "stop_price"),
        quote=_quote_from_mapping(_mapping(value["quote"])),
        context=_context_from_mapping(_mapping(value["context"])),
        created_at=_datetime_at(value, "created_at"),
        expires_at=_datetime_at(value, "expires_at"),
        estimated_fee=_decimal_at(value, "estimated_fee"),
        estimated_slippage=_decimal_at(value, "estimated_slippage"),
        estimated_funding=_decimal_at(value, "estimated_funding"),
        planned_loss=_decimal_at(value, "planned_loss"),
        gap_stressed_loss=_decimal_at(value, "gap_stressed_loss"),
        leverage=_decimal_at(value, "leverage"),
        notional=_decimal_at(value, "notional"),
        futures_margin=_optional_decimal_at(value, "futures_margin"),
        futures_maintenance_margin=_optional_decimal_at(value, "futures_maintenance_margin"),
        liquidation_distance=_optional_decimal_at(value, "liquidation_distance"),
        liquidation_price=_optional_decimal_at(value, "liquidation_price"),
        mark_price=_optional_decimal_at(value, "mark_price"),
        liquidation_buffer=_decimal_at(value, "liquidation_buffer"),
        trigger_basis=_optional_text(value, "trigger_basis"),
    )


def _risk_request_mapping(value: RiskRequest) -> dict[str, object]:
    return {
        "symbol": value.symbol,
        "base_asset": value.base_asset,
        "market": value.market.value,
        "direction": value.direction.value,
        "equity": _decimal_text(value.equity),
        "planned_loss": _decimal_text(value.planned_loss),
        "spot_budget": _decimal_text(value.spot_budget),
        "futures_margin": _decimal_text(value.futures_margin),
        "futures_notional": _decimal_text(value.futures_notional),
        "leverage": _decimal_text(value.leverage),
        "gap_stressed_loss": _decimal_text(value.gap_stressed_loss),
        "stop_price": _decimal_text(value.stop_price),
        "liquidation_price": _optional_decimal_text(value.liquidation_price),
        "mark_price": _optional_decimal_text(value.mark_price),
        "liquidation_buffer": _decimal_text(value.liquidation_buffer),
        "trigger_basis": value.trigger_basis,
    }


_RISK_REQUEST_KEYS = {
    "symbol",
    "base_asset",
    "market",
    "direction",
    "equity",
    "planned_loss",
    "spot_budget",
    "futures_margin",
    "futures_notional",
    "leverage",
    "gap_stressed_loss",
    "stop_price",
    "liquidation_price",
    "mark_price",
    "liquidation_buffer",
    "trigger_basis",
}


def _risk_request_from_mapping(value: Mapping[str, object]) -> RiskRequest:
    _exact_keys(value, _RISK_REQUEST_KEYS)
    return RiskRequest(
        symbol=_text(value, "symbol"),
        base_asset=_text(value, "base_asset"),
        market=MarketType(_text(value, "market")),
        direction=PositionDirection(_text(value, "direction")),
        equity=_decimal_at(value, "equity"),
        planned_loss=_decimal_at(value, "planned_loss"),
        spot_budget=_decimal_at(value, "spot_budget"),
        futures_margin=_decimal_at(value, "futures_margin"),
        futures_notional=_decimal_at(value, "futures_notional"),
        leverage=_decimal_at(value, "leverage"),
        gap_stressed_loss=_decimal_at(value, "gap_stressed_loss"),
        stop_price=_decimal_at(value, "stop_price"),
        liquidation_price=_optional_decimal_at(value, "liquidation_price"),
        mark_price=_optional_decimal_at(value, "mark_price"),
        liquidation_buffer=_decimal_at(value, "liquidation_buffer"),
        trigger_basis=_optional_text(value, "trigger_basis"),
    )


def _risk_snapshot_mapping(value: RiskSnapshot) -> dict[str, object]:
    return {
        "aggregate_open_risk": _decimal_text(value.aggregate_open_risk),
        "spot_budget": _decimal_text(value.spot_budget),
        "futures_margin": _decimal_text(value.futures_margin),
        "futures_notional": _decimal_text(value.futures_notional),
        "manual_intents": value.manual_intents,
        "external_or_orphaned": value.external_or_orphaned,
        "daily_loss": _decimal_text(value.daily_loss),
        "drawdown": _decimal_text(value.drawdown),
    }


def _risk_snapshot_from_mapping(value: Mapping[str, object]) -> RiskSnapshot:
    _exact_keys(
        value,
        {
            "aggregate_open_risk",
            "spot_budget",
            "futures_margin",
            "futures_notional",
            "manual_intents",
            "external_or_orphaned",
            "daily_loss",
            "drawdown",
        },
    )
    return RiskSnapshot(
        aggregate_open_risk=_decimal_at(value, "aggregate_open_risk"),
        spot_budget=_decimal_at(value, "spot_budget"),
        futures_margin=_decimal_at(value, "futures_margin"),
        futures_notional=_decimal_at(value, "futures_notional"),
        manual_intents=_int(value, "manual_intents"),
        external_or_orphaned=_bool(value, "external_or_orphaned"),
        daily_loss=_decimal_at(value, "daily_loss"),
        drawdown=_decimal_at(value, "drawdown"),
    )


_ENVELOPE_KEYS = {
    "schema",
    "payload_ref",
    "intent_id",
    "reservation_id",
    "preview_id",
    "preview_hash",
    "context_hash",
    "metadata_hash",
    "risk_state_hash",
    "account_state_hash",
    "authority",
    "environment",
    "market",
    "direction",
    "symbol",
    "base_asset",
    "hashed_account",
    "live_locked",
    "risk_policy_version",
    "risk_policy_hash",
    "preview_quote",
    "preview",
    "risk_request",
    "initial_equity",
    "initial_risk_snapshot",
    "fingerprint",
}


def _canonical_json(value: Mapping[str, object]) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _is_hash(value: object) -> bool:
    return isinstance(value, str) and is_canonical_sha256_reference(value)


def _is_payload_ref(value: object) -> bool:
    return isinstance(value, str) and _PAYLOAD_REF.fullmatch(value) is not None


def _is_uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError, AttributeError:
        return False


def _positive_decimal(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _decimal_text(value: Decimal) -> str:
    try:
        return canonical_decimal_text(value)
    except TypeError, ValueError, DecimalException:
        raise PreSendError("finite_decimal_required") from None


def _optional_decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else _decimal_text(value)


def _timestamp(value: datetime) -> str:
    try:
        normalized = ensure_utc(value).astimezone(UTC)
    except TypeError, ValueError:
        raise PreSendError("utc_datetime_required") from None
    return normalized.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise TypeError
    return cast("dict[str, object]", value)


def _sequence(value: object) -> Sequence[object]:
    if not isinstance(value, list):
        raise TypeError
    return cast("list[object]", value)


def _exact_keys(value: Mapping[str, object], expected: set[str]) -> None:
    if set(value) != expected:
        raise ValueError


def _text(value: Mapping[str, object], key: str) -> str:
    result = value[key]
    if not isinstance(result, str):
        raise TypeError
    return result


def _optional_text(value: Mapping[str, object], key: str) -> str | None:
    result = value[key]
    if result is not None and not isinstance(result, str):
        raise TypeError
    return result


def _bool(value: Mapping[str, object], key: str) -> bool:
    result = value[key]
    if not isinstance(result, bool):
        raise TypeError
    return result


def _int(value: Mapping[str, object], key: str) -> int:
    result = value[key]
    if isinstance(result, bool) or not isinstance(result, int):
        raise TypeError
    return result


def _decimal_value(value: object) -> Decimal:
    if not isinstance(value, str):
        raise TypeError
    try:
        result = Decimal(value)
    except InvalidOperation, ValueError:
        raise ValueError from None
    if not result.is_finite() or canonical_decimal_text(result) != value:
        raise ValueError
    return result


def _decimal_at(value: Mapping[str, object], key: str) -> Decimal:
    return _decimal_value(value[key])


def _optional_decimal_at(value: Mapping[str, object], key: str) -> Decimal | None:
    result = value[key]
    return None if result is None else _decimal_value(result)


def _datetime_at(value: Mapping[str, object], key: str) -> datetime:
    text = _text(value, key)
    if not text.endswith("Z"):
        raise ValueError
    try:
        result = datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError:
        raise ValueError from None
    if _timestamp(result) != text:
        raise ValueError
    return result
