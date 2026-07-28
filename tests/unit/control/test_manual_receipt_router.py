"""Telegram 수동 주문 라우터의 영수증·권한 경계를 검증한다.

---

AI-Structured English:
- Authentication happens before a durable receipt reaches the service.
- Raw Telegram callback identifiers are hashed at the router boundary.
- Replay state belongs to the durable service, not to router process memory.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from money_pipe.control.telegram.authority import (
    ManualIngressCapability,
    ManualIngressIssuer,
    create_manual_ingress_pair,
)
from money_pipe.control.telegram.manual_router import (
    ManualTelegramRouter,
    ManualTelegramRouterError,
)
from money_pipe.persistence.confirmation import TelegramUpdateReceipt

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 17, tzinfo=UTC)


def _sha(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


PRINCIPAL_REF = _sha("authorized-principal")
CHAT_REF = _sha("authorized-private-chat")


@dataclass(frozen=True, slots=True)
class Principal:
    principal_ref: str | None
    chat_ref: str | None
    chat_type: str = "private"


class RecordingManualService:
    def __init__(self, verifier: object) -> None:
        self.verifier = verifier
        self.prepare_calls: list[TelegramUpdateReceipt] = []
        self.confirm_calls: list[TelegramUpdateReceipt] = []
        self.offset = 0

    def require_ingress_issuer(self, issuer: ManualIngressIssuer) -> None:
        self.verifier.require_issuer(issuer)  # type: ignore[attr-defined]

    async def prepare(
        self,
        *,
        raw_text: str,
        budget: Decimal,
        receipt: TelegramUpdateReceipt,
        ingress: ManualIngressCapability,
    ) -> TelegramUpdateReceipt:
        del raw_text, budget
        self.verifier.verify(ingress)  # type: ignore[attr-defined]
        self.prepare_calls.append(receipt)
        return receipt

    async def confirm(
        self,
        *,
        preview_id: str,
        nonce: str,
        receipt: TelegramUpdateReceipt,
        ingress: ManualIngressCapability,
    ) -> TelegramUpdateReceipt:
        del preview_id, nonce
        self.verifier.verify(ingress)  # type: ignore[attr-defined]
        self.confirm_calls.append(receipt)
        return receipt

    async def submit_confirmed(self, command: object, confirmation: object) -> str:
        del command, confirmation
        return "intent"

    async def next_polling_offset(self) -> int:
        return self.offset


def _router() -> tuple[ManualTelegramRouter, RecordingManualService]:
    pair = create_manual_ingress_pair(
        principal_ref=PRINCIPAL_REF,
        chat_ref=CHAT_REF,
    )
    service = RecordingManualService(pair.verifier)
    router = ManualTelegramRouter(
        authorized_principal=Principal(PRINCIPAL_REF, CHAT_REF),
        manual_service=service,  # type: ignore[arg-type]
        ingress_issuer=pair.issuer,
        clock=lambda: NOW,
    )
    return router, service


async def test_unauthorized_update_never_reaches_receipt_service_or_watermark() -> None:
    router, service = _router()

    with pytest.raises(
        ManualTelegramRouterError,
        match="unauthorized_telegram_principal",
    ):
        await router.prepare(
            principal=Principal(_sha("intruder"), CHAT_REF),
            raw_text="/USDT",
            budget=Decimal("1"),
            telegram_receipt_ref=_sha("unauthorized-update"),
            update_id=41,
        )

    assert service.prepare_calls == []
    assert service.offset == 0


async def test_raw_callback_identifier_is_hashed_before_service_boundary() -> None:
    router, service = _router()
    raw_callback_id = "raw-callback-id-must-not-cross-boundary"

    receipt = await router.confirm(
        principal=Principal(PRINCIPAL_REF, CHAT_REF),
        preview_id="00000000-0000-0000-0000-000000000001",
        nonce="opaque-confirmation-nonce",
        callback_query_id=raw_callback_id,
        update_id=42,
    )

    expected = _sha(raw_callback_id)
    assert receipt is service.confirm_calls[0]
    assert receipt.callback_query_ref == expected
    assert raw_callback_id not in repr(receipt)


def test_router_has_no_process_local_replay_state() -> None:
    assert {
        "_consumed_callback_refs",
        "_consumed_confirmation_refs",
        "_pending",
        "_confirmed_commands",
    }.isdisjoint(ManualTelegramRouter.__slots__)
