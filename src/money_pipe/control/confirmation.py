"""Single-use, state-bound confirmation records for manual previews."""

import hashlib
import hmac
import secrets
from base64 import urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from threading import RLock
from typing import Protocol, runtime_checkable

from money_pipe.domain.errors import UtcDatetimeError
from money_pipe.domain.values import ensure_utc
from money_pipe.risk.preview import (
    OrderPreview,
    PreviewContext,
    Quote,
    adverse_price_exceeded,
    preview_price_ladder_valid,
    price_ladder_crossed,
    quote_validation_error,
)


class ConfirmationStatus(StrEnum):
    """Closed lifecycle for a confirmation nonce."""

    PENDING = "PENDING"
    CONSUMED = "CONSUMED"
    EXPIRED = "EXPIRED"
    INVALIDATED = "INVALIDATED"


class ConfirmationError(ValueError):
    """Stable, secret-safe confirmation rejection."""


@runtime_checkable
class ConfirmationNonceIssuer(Protocol):
    """Deterministically issue a restart-safe callback nonce."""

    def issue(
        self,
        *,
        telegram_receipt_ref: str,
        preview_id: str,
    ) -> str: ...


class HmacConfirmationNonceIssuer:
    """Derive a nonce without storing its plaintext form."""

    __slots__ = ("_secret",)

    def __init__(self, secret: bytes) -> None:
        if type(secret) is not bytes or not secret:
            raise ConfirmationError("confirmation_nonce_secret_required")
        self._secret = secret

    def issue(
        self,
        *,
        telegram_receipt_ref: str,
        preview_id: str,
    ) -> str:
        if (
            not isinstance(telegram_receipt_ref, str)
            or not telegram_receipt_ref
            or not isinstance(preview_id, str)
            or not preview_id
        ):
            raise ConfirmationError("confirmation_nonce_binding_required")
        canonical = (
            "MANUAL_CONFIRM_V1\0"
            + telegram_receipt_ref
            + "\0"
            + preview_id
        ).encode("utf-8")
        digest = hmac.digest(self._secret, canonical, "sha256")
        return urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass(frozen=True, slots=True)
class Confirmation:
    """Persistable confirmation state; nonce material itself is never retained."""

    preview_id: str
    nonce_hash: str
    preview_hash: str
    context_hash: str
    telegram_receipt_ref: str
    expires_at: datetime
    status: ConfirmationStatus
    confirmed_at: datetime
    consumed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class IssuedConfirmation:
    """One callback nonce and its non-secret record reference."""

    nonce: str
    preview_id: str
    expires_at: datetime


@runtime_checkable
class ConfirmationStore(Protocol):
    """CAS persistence port required from the durable T037 adapter."""

    def create(self, confirmation: Confirmation) -> bool:
        """Atomically create unique preview and nonce references."""

    def get_by_nonce_hash(self, nonce_hash: str) -> Confirmation | None:
        """Read a confirmation by non-secret nonce digest."""

    def compare_and_set(
        self,
        nonce_hash: str,
        expected_status: ConfirmationStatus,
        updated: Confirmation,
    ) -> bool:
        """Atomically persist a one-way status transition if status still matches."""

    def status_by_preview_id(self, preview_id: str) -> ConfirmationStatus | None:
        """Read status through a non-secret preview reference."""


class InMemoryConfirmationStore:
    """Process-local CAS reference; it makes no durability claim."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._by_nonce_hash: dict[str, Confirmation] = {}
        self._by_preview_id: dict[str, str] = {}

    def create(self, confirmation: Confirmation) -> bool:
        """Create both unique indexes under one process-local lock."""
        with self._lock:
            if (
                confirmation.nonce_hash in self._by_nonce_hash
                or confirmation.preview_id in self._by_preview_id
            ):
                return False
            self._by_nonce_hash[confirmation.nonce_hash] = confirmation
            self._by_preview_id[confirmation.preview_id] = confirmation.nonce_hash
            return True

    def get_by_nonce_hash(self, nonce_hash: str) -> Confirmation | None:
        """Return the immutable current record under the store lock."""
        with self._lock:
            return self._by_nonce_hash.get(nonce_hash)

    def compare_and_set(
        self,
        nonce_hash: str,
        expected_status: ConfirmationStatus,
        updated: Confirmation,
    ) -> bool:
        """Transition one record only when its observed state remains current."""
        with self._lock:
            current = self._by_nonce_hash.get(nonce_hash)
            if current is None or current.status is not expected_status:
                return False
            if current.preview_id != updated.preview_id or current.nonce_hash != updated.nonce_hash:
                return False
            self._by_nonce_hash[nonce_hash] = updated
            return True

    def status_by_preview_id(self, preview_id: str) -> ConfirmationStatus | None:
        """Read current state without exposing the nonce digest."""
        with self._lock:
            nonce_hash = self._by_preview_id.get(preview_id)
            if nonce_hash is None:
                return None
            return self._by_nonce_hash[nonce_hash].status


class ConfirmationBook:
    """Confirmation service whose transitions depend on a CAS-capable store."""

    def __init__(
        self,
        *,
        nonce_factory: Callable[[], str] | None = None,
        store: ConfirmationStore | None = None,
    ) -> None:
        self._nonce_factory = nonce_factory or (lambda: secrets.token_urlsafe(32))
        self._store = store or InMemoryConfirmationStore()

    @property
    def store(self) -> ConfirmationStore:
        """Expose the persistence contract for adapter composition and tests."""
        return self._store

    def issue(
        self,
        preview: OrderPreview,
        now: datetime,
        *,
        telegram_receipt_ref: str,
    ) -> IssuedConfirmation:
        """Issue one nonce cryptographically bound to the exact preview and receipt."""
        _require_utc(now)
        if now < preview.created_at:
            raise ConfirmationError("time_regression")
        if now >= preview.expires_at:
            raise ConfirmationError("preview_expired")
        if not telegram_receipt_ref:
            raise ConfirmationError("telegram_receipt_ref_required")
        nonce = self._nonce_factory()
        if not nonce:
            raise ConfirmationError("nonce_required")
        nonce_hash = _nonce_hash(nonce)
        confirmation = Confirmation(
            preview_id=preview.preview_id,
            nonce_hash=nonce_hash,
            preview_hash=preview.preview_hash,
            context_hash=preview.context_hash,
            telegram_receipt_ref=telegram_receipt_ref,
            expires_at=preview.expires_at,
            status=ConfirmationStatus.PENDING,
            confirmed_at=now,
        )
        if not self._store.create(confirmation):
            if self._store.status_by_preview_id(preview.preview_id) is not None:
                raise ConfirmationError("confirmation_already_issued")
            raise ConfirmationError("nonce_collision")
        return IssuedConfirmation(
            nonce=nonce,
            preview_id=preview.preview_id,
            expires_at=preview.expires_at,
        )

    def consume(
        self,
        *,
        preview: OrderPreview,
        nonce: str,
        current_quote: Quote,
        current_context: PreviewContext,
        now: datetime,
    ) -> Confirmation:
        """Consume through one CAS after all state, clock, and market rechecks."""
        nonce_hash = _nonce_hash(nonce)
        confirmation = self._store.get_by_nonce_hash(nonce_hash)
        if confirmation is None:
            raise ConfirmationError("confirmation_not_found")
        try:
            consumed = validate_confirmation(
                confirmation=confirmation,
                preview=preview,
                current_quote=current_quote,
                current_context=current_context,
                now=now,
            )
        except ConfirmationError as error:
            if str(error) in {
                "time_regression",
                "context_changed",
                "quote_stale",
                "invalid_current_quote",
                "price_ladder_crossed",
                "adverse_price",
            }:
                self._invalidate(confirmation, str(error))
            if str(error) == "confirmation_expired":
                self._transition_or_raise(
                    confirmation,
                    status=ConfirmationStatus.EXPIRED,
                    reason=str(error),
                )
            raise
        if self._store.compare_and_set(
            nonce_hash,
            ConfirmationStatus.PENDING,
            consumed,
        ):
            return consumed
        current = self._store.get_by_nonce_hash(nonce_hash)
        if current is None:
            raise ConfirmationError("confirmation_not_found")
        _raise_terminal_status(current)
        raise ConfirmationError("confirmation_state_conflict")

    def status(self, preview_id: str) -> ConfirmationStatus | None:
        """Return current status without exposing a nonce or its hash."""
        return self._store.status_by_preview_id(preview_id)

    def _invalidate(self, confirmation: Confirmation, reason: str) -> None:
        self._transition_or_raise(
            confirmation,
            status=ConfirmationStatus.INVALIDATED,
            reason=reason,
        )

    def _transition_or_raise(
        self,
        confirmation: Confirmation,
        *,
        status: ConfirmationStatus,
        reason: str,
    ) -> None:
        updated = replace(confirmation, status=status)
        if self._store.compare_and_set(
            confirmation.nonce_hash,
            ConfirmationStatus.PENDING,
            updated,
        ):
            raise ConfirmationError(reason)
        current = self._store.get_by_nonce_hash(confirmation.nonce_hash)
        if current is None:
            raise ConfirmationError("confirmation_not_found")
        _raise_terminal_status(current)
        raise ConfirmationError("confirmation_state_conflict")


def _raise_terminal_status(confirmation: Confirmation) -> None:
    if confirmation.status is ConfirmationStatus.CONSUMED:
        raise ConfirmationError("confirmation_consumed")
    if confirmation.status is ConfirmationStatus.EXPIRED:
        raise ConfirmationError("confirmation_expired")
    if confirmation.status is ConfirmationStatus.INVALIDATED:
        raise ConfirmationError("confirmation_invalidated")


def _require_utc(value: datetime) -> None:
    try:
        ensure_utc(value)
    except UtcDatetimeError, AttributeError, TypeError:
        raise ConfirmationError("utc_datetime_required") from None


def _nonce_hash(nonce: str) -> str:
    if not nonce:
        raise ConfirmationError("nonce_required")
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def confirmation_nonce_hash(nonce: str) -> str:
    """Return the canonical non-secret digest persisted by durable adapters."""
    if not isinstance(nonce, str) or not nonce:
        raise ConfirmationError("nonce_required")
    return "sha256:" + hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def validate_confirmation(
    *,
    confirmation: Confirmation,
    preview: OrderPreview,
    current_quote: Quote,
    current_context: PreviewContext,
    now: datetime,
) -> Confirmation:
    """Purely validate a pending confirmation and return its consumed value."""
    _require_utc(now)
    if not isinstance(confirmation, Confirmation):
        raise ConfirmationError("confirmation_required")
    _raise_terminal_status(confirmation)
    if now < preview.created_at or now < confirmation.confirmed_at:
        raise ConfirmationError("time_regression")
    if now >= confirmation.expires_at:
        raise ConfirmationError("confirmation_expired")
    if (
        confirmation.preview_id != preview.preview_id
        or confirmation.preview_hash != preview.preview_hash
    ):
        raise ConfirmationError("preview_mismatch")
    if confirmation.context_hash != current_context.context_hash:
        raise ConfirmationError("context_changed")
    quote_error = quote_validation_error(
        current_quote,
        now,
        not_before=preview.quote.captured_at,
    )
    if quote_error is not None:
        raise ConfirmationError(
            "quote_stale"
            if quote_error == "quote_stale"
            else "invalid_current_quote"
        )
    if not preview_price_ladder_valid(preview) or price_ladder_crossed(
        preview,
        current_quote,
    ):
        raise ConfirmationError("price_ladder_crossed")
    if adverse_price_exceeded(preview, current_quote):
        raise ConfirmationError("adverse_price")
    return replace(
        confirmation,
        status=ConfirmationStatus.CONSUMED,
        consumed_at=now,
    )
