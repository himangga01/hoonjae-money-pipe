"""Fail-closed cancel, exit, stop, emergency flatten, and resume orchestration."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from money_pipe.config import is_canonical_sha256_reference
from money_pipe.control.telegram.commands import (
    CommandError,
    ControlStepUpEvidence,
    DurableControlStepUpAuthority,
)
from money_pipe.domain.errors import SafeDomainError
from money_pipe.domain.values import ensure_utc
from money_pipe.execution.execution_control import (
    ExecutionControl,
    ExecutionControlState,
    pause_new_exposure,
    recover_paused_execution,
)


class ControlServiceError(SafeDomainError):
    """A control mutation lacks current authoritative and one-use evidence."""


class ControlAction(StrEnum):
    CANCEL = "CANCEL"
    EXIT = "EXIT"
    STOP = "STOP"
    RESUME = "RESUME"
    EMERGENCY_FLATTEN = "EMERGENCY_FLATTEN"


@dataclass(frozen=True, slots=True)
class ControlOrder:
    order_id: str
    target_ref: str
    bot_owned: bool
    exposure_increasing: bool
    protective: bool

    def __post_init__(self) -> None:
        if (
            not isinstance(self.order_id, str)
            or not self.order_id
            or not isinstance(self.target_ref, str)
            or not self.target_ref
        ):
            raise ControlServiceError("canonical_control_order_required")
        if not all(
            isinstance(value, bool)
            for value in (self.bot_owned, self.exposure_increasing, self.protective)
        ):
            raise ControlServiceError("boolean_control_order_flags_required")
        if self.protective and self.exposure_increasing:
            raise ControlServiceError("protective_order_cannot_increase_exposure")


@dataclass(frozen=True, slots=True)
class AuthoritativeControlSnapshot:
    snapshot_ref: str
    environment: str
    hashed_account: str
    owned_quantity: Decimal
    orders: tuple[ControlOrder, ...]
    orphaned: bool
    reconciled: bool
    audit_head: str
    event_watermark: str
    captured_at: datetime

    def __post_init__(self) -> None:
        if not all(
            is_canonical_sha256_reference(value)
            for value in (
                self.snapshot_ref,
                self.hashed_account,
                self.audit_head,
                self.event_watermark,
            )
        ):
            raise ControlServiceError("canonical_control_snapshot_refs_required")
        if self.environment not in {"TESTNET", "LIVE"}:
            raise ControlServiceError("control_environment_required")
        _nonnegative_decimal(self.owned_quantity)
        if (
            not isinstance(self.orders, tuple)
            or not all(isinstance(order, ControlOrder) for order in self.orders)
            or len({order.order_id for order in self.orders}) != len(self.orders)
        ):
            raise ControlServiceError("canonical_control_orders_required")
        if not isinstance(self.orphaned, bool) or not isinstance(self.reconciled, bool):
            raise ControlServiceError("boolean_control_snapshot_flags_required")
        try:
            ensure_utc(self.captured_at)
        except TypeError, ValueError:
            raise ControlServiceError("utc_control_snapshot_required") from None


@dataclass(frozen=True, slots=True)
class ControlPreview:
    preview_ref: str
    action: ControlAction
    target_ref: str
    quantity: Decimal
    environment: str
    impact: str
    snapshot_ref: str
    incident_epoch: int
    control_version: int
    audit_head: str
    event_watermark: str
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ControlResult:
    control: ExecutionControl
    action: ControlAction
    cancelled_order_ids: tuple[str, ...] = ()
    preserved_order_ids: tuple[str, ...] = ()
    close_quantity: Decimal | None = None


class ControlSnapshotReader(Protocol):
    async def read(self) -> AuthoritativeControlSnapshot: ...


class DurableControlActionWriter(Protocol):
    """Persist outbox mutations; implementations must not call Gate inline."""

    async def cancel_orders(
        self,
        order_ids: tuple[str, ...],
        *,
        incident_epoch: int,
    ) -> None: ...

    async def fenced_close(
        self,
        target_ref: str,
        quantity: Decimal,
        *,
        incident_epoch: int,
        idempotency_key: str,
        action_ref: str,
    ) -> str: ...


class ControlService:
    """Coordinate one account control state with current REST-derived evidence."""

    PREVIEW_TTL = timedelta(seconds=60)

    __slots__ = (
        "_action_writer",
        "_callbacks",
        "_clock",
        "_control",
        "_lock",
        "_previews",
        "_sequence",
        "_snapshot_reader",
        "_step_up_authority",
        "_used_previews",
    )

    def __init__(
        self,
        *,
        control: ExecutionControl,
        snapshot_reader: ControlSnapshotReader,
        action_writer: DurableControlActionWriter,
        clock,
        step_up_authority: DurableControlStepUpAuthority | None = None,
    ) -> None:
        if not isinstance(control, ExecutionControl):
            raise ControlServiceError("execution_control_required")
        self._control = control
        self._snapshot_reader = snapshot_reader
        self._action_writer = action_writer
        self._clock = clock
        self._step_up_authority = step_up_authority
        self._sequence = 0
        self._previews: dict[str, ControlPreview] = {}
        self._used_previews: set[str] = set()
        self._callbacks: set[str] = set()
        self._lock = asyncio.Lock()

    @property
    def control(self) -> ExecutionControl:
        return self._control

    async def stop_new_exposure(self) -> ControlResult:
        """Pause immediately, then persist cancellation of owned entry orders only."""
        async with self._lock:
            now = ensure_utc(self._clock())
            self._control = pause_new_exposure(
                self._control,
                reason="user_stop",
                occurred_at=now,
            )
            snapshot = await self._snapshot_reader.read()
            self._require_account_snapshot(snapshot)
            cancelled = tuple(
                sorted(
                    order.order_id
                    for order in snapshot.orders
                    if order.bot_owned
                    and order.exposure_increasing
                    and not order.protective
                )
            )
            preserved = tuple(
                sorted(
                    order.order_id
                    for order in snapshot.orders
                    if order.order_id not in cancelled
                )
            )
            if cancelled:
                await self._action_writer.cancel_orders(
                    cancelled,
                    incident_epoch=self._control.incident_epoch,
                )
            return ControlResult(
                control=self._control,
                action=ControlAction.STOP,
                cancelled_order_ids=cancelled,
                preserved_order_ids=preserved,
            )

    async def prepare(
        self,
        *,
        action: ControlAction,
        target_ref: str,
        quantity: Decimal,
        impact: str,
    ) -> ControlPreview:
        if action not in {
            ControlAction.CANCEL,
            ControlAction.EXIT,
            ControlAction.RESUME,
            ControlAction.EMERGENCY_FLATTEN,
        }:
            raise ControlServiceError("preview_control_action_required")
        if (
            not isinstance(target_ref, str)
            or not target_ref
            or not isinstance(impact, str)
            or not impact
        ):
            raise ControlServiceError("canonical_control_target_required")
        _nonnegative_decimal(quantity)
        if action in {ControlAction.EXIT, ControlAction.EMERGENCY_FLATTEN} and quantity <= 0:
            raise ControlServiceError("positive_close_quantity_required")
        async with self._lock:
            now = ensure_utc(self._clock())
            snapshot = await self._snapshot_reader.read()
            self._require_account_snapshot(snapshot)
            if snapshot.orphaned:
                raise ControlServiceError("orphaned_account_state")
            self._sequence += 1
            material = "|".join(
                (
                    "CONTROL_PREVIEW_V1",
                    action.value,
                    target_ref,
                    str(quantity),
                    snapshot.environment,
                    impact,
                    snapshot.snapshot_ref,
                    str(self._control.incident_epoch),
                    str(self._control.version),
                    snapshot.audit_head,
                    snapshot.event_watermark,
                    now.isoformat(),
                    str(self._sequence),
                )
            ).encode("utf-8")
            preview_ref = "sha256:" + hashlib.sha256(material).hexdigest()
            preview = ControlPreview(
                preview_ref=preview_ref,
                action=action,
                target_ref=target_ref,
                quantity=quantity,
                environment=snapshot.environment,
                impact=impact,
                snapshot_ref=snapshot.snapshot_ref,
                incident_epoch=self._control.incident_epoch,
                control_version=self._control.version,
                audit_head=snapshot.audit_head,
                event_watermark=snapshot.event_watermark,
                issued_at=now,
                expires_at=now + self.PREVIEW_TTL,
            )
            self._previews[preview_ref] = preview
            return preview

    async def confirm(
        self,
        preview_ref: str,
        *,
        callback_ref: str,
        step_up: ControlStepUpEvidence | None = None,
    ) -> ControlResult:
        async with self._lock:
            preview = self._previews.get(preview_ref)
            if preview is None:
                raise ControlServiceError("control_preview_not_found")
            if preview_ref in self._used_previews:
                raise ControlServiceError("control_preview_replayed")
            if not isinstance(callback_ref, str) or not callback_ref:
                raise ControlServiceError("control_callback_required")
            if callback_ref in self._callbacks:
                raise ControlServiceError("control_callback_replayed")
            now = ensure_utc(self._clock())
            if now >= preview.expires_at:
                raise ControlServiceError("control_preview_expired")
            if (
                preview.incident_epoch != self._control.incident_epoch
                or preview.control_version != self._control.version
            ):
                raise ControlServiceError("control_preview_stale")
            snapshot = await self._snapshot_reader.read()
            self._require_account_snapshot(snapshot)
            if (
                snapshot.snapshot_ref != preview.snapshot_ref
                or snapshot.environment != preview.environment
            ):
                raise ControlServiceError("control_snapshot_changed")
            if snapshot.orphaned or not snapshot.reconciled:
                raise ControlServiceError("authoritative_reconciliation_required")
            verified_flatten_step_up: ControlStepUpEvidence | None = None
            if preview.action is ControlAction.RESUME:
                await self._require_step_up(
                    preview,
                    step_up,
                    now=now,
                    callback_ref=callback_ref,
                )
            elif preview.action is ControlAction.EMERGENCY_FLATTEN:
                verified_flatten_step_up = self._verify_step_up_binding(
                    preview,
                    step_up,
                    now=now,
                )

            cancelled: tuple[str, ...] = ()
            close_quantity: Decimal | None = None
            if preview.action is ControlAction.CANCEL:
                matched = tuple(
                    order
                    for order in snapshot.orders
                    if order.order_id == preview.target_ref
                )
                if len(matched) != 1 or not matched[0].bot_owned:
                    raise ControlServiceError("owned_cancel_target_required")
                cancelled = (preview.target_ref,)
                await self._action_writer.cancel_orders(
                    cancelled,
                    incident_epoch=self._control.incident_epoch,
                )
            elif preview.action in {
                ControlAction.EXIT,
                ControlAction.EMERGENCY_FLATTEN,
            }:
                if preview.quantity > snapshot.owned_quantity:
                    raise ControlServiceError("close_exceeds_authoritative_owned")
                idempotency_key, action_ref = _control_action_identity(preview)
                persisted_action_ref = await self._action_writer.fenced_close(
                    preview.target_ref,
                    preview.quantity,
                    incident_epoch=self._control.incident_epoch,
                    idempotency_key=idempotency_key,
                    action_ref=action_ref,
                )
                if persisted_action_ref != action_ref:
                    raise ControlServiceError("durable_control_action_receipt_required")
                if preview.action is ControlAction.EMERGENCY_FLATTEN:
                    if verified_flatten_step_up is None:
                        raise ControlServiceError("control_step_up_required")
                    await self._consume_verified_step_up(
                        preview,
                        verified_flatten_step_up,
                        callback_ref=callback_ref,
                    )
                close_quantity = preview.quantity
            elif preview.action is ControlAction.RESUME:
                if self._control.state is not ExecutionControlState.PAUSE_NEW_EXPOSURE:
                    raise ControlServiceError("paused_control_required")
                self._control = recover_paused_execution(
                    self._control,
                    expected_incident_epoch=preview.incident_epoch,
                    expected_version=preview.control_version,
                    reconciliation_ref=snapshot.snapshot_ref,
                    occurred_at=now,
                )

            self._used_previews.add(preview_ref)
            self._callbacks.add(callback_ref)
            return ControlResult(
                control=self._control,
                action=preview.action,
                cancelled_order_ids=cancelled,
                close_quantity=close_quantity,
            )

    def _require_account_snapshot(self, snapshot: AuthoritativeControlSnapshot) -> None:
        if not isinstance(snapshot, AuthoritativeControlSnapshot):
            raise ControlServiceError("authoritative_control_snapshot_required")
        if (
            snapshot.environment != self._control.account.environment
            or snapshot.hashed_account != self._control.account.hashed_account
            or snapshot.captured_at > ensure_utc(self._clock())
        ):
            raise ControlServiceError("control_snapshot_binding_mismatch")

    async def _require_step_up(
        self,
        preview: ControlPreview,
        step_up: ControlStepUpEvidence | None,
        *,
        now: datetime,
        callback_ref: str,
    ) -> None:
        if step_up is None:
            raise ControlServiceError("control_step_up_required")
        authority = self._step_up_authority
        if authority is None:
            raise ControlServiceError("durable_control_step_up_required")
        try:
            await authority.verify_and_consume(
                step_up,
                challenge_ref=preview.preview_ref,
                incident_epoch=preview.incident_epoch,
                audit_head=preview.audit_head,
                event_watermark=preview.event_watermark,
                issued_at=preview.issued_at,
                expires_at=preview.expires_at,
                now=now,
                callback_ref=callback_ref,
                operation=preview.action.value,
            )
        except CommandError as error:
            raise ControlServiceError(str(error)) from None

    def _verify_step_up_binding(
        self,
        preview: ControlPreview,
        step_up: ControlStepUpEvidence | None,
        *,
        now: datetime,
    ) -> ControlStepUpEvidence:
        if step_up is None:
            raise ControlServiceError("control_step_up_required")
        authority = self._step_up_authority
        if authority is None:
            raise ControlServiceError("durable_control_step_up_required")
        try:
            return authority.verify_binding(
                step_up,
                challenge_ref=preview.preview_ref,
                incident_epoch=preview.incident_epoch,
                audit_head=preview.audit_head,
                event_watermark=preview.event_watermark,
                issued_at=preview.issued_at,
                expires_at=preview.expires_at,
                now=now,
            )
        except CommandError as error:
            raise ControlServiceError(str(error)) from None

    async def _consume_verified_step_up(
        self,
        preview: ControlPreview,
        step_up: ControlStepUpEvidence,
        *,
        callback_ref: str,
    ) -> None:
        authority = self._step_up_authority
        if authority is None:
            raise ControlServiceError("durable_control_step_up_required")
        try:
            await authority.consume_verified(
                step_up,
                callback_ref=callback_ref,
                operation=preview.action.value,
            )
        except CommandError as error:
            raise ControlServiceError(str(error)) from None


def _control_action_identity(preview: ControlPreview) -> tuple[str, str]:
    digest = hashlib.sha256(
        (
            "CONTROL_ACTION_V1|"
            + preview.action.value
            + "|"
            + preview.preview_ref
        ).encode("ascii")
    ).hexdigest()
    return "control-action-" + digest, "sha256:" + digest


def _nonnegative_decimal(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ControlServiceError("nonnegative_control_quantity_required")


__all__ = [
    "AuthoritativeControlSnapshot",
    "ControlAction",
    "ControlOrder",
    "ControlPreview",
    "ControlResult",
    "ControlService",
    "ControlServiceError",
    "ControlSnapshotReader",
    "DurableControlActionWriter",
]
