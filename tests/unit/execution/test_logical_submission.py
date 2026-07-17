"""Golden tests for deterministic Gate logical submission identities."""

import re
from dataclasses import fields, replace
from decimal import Decimal

import pytest

from money_pipe.config import Environment
from money_pipe.domain.enums import OrderLegType, OrderSide, SubmissionAction
from money_pipe.execution.identity import (
    LogicalSubmission,
    LogicalSubmissionCollisionError,
    LogicalSubmissionRegistry,
    canonical_submission_bytes,
    logical_client_text,
)


def submission() -> LogicalSubmission:
    return LogicalSubmission(
        environment=Environment.TESTNET,
        hashed_subaccount="sha256:" + "a" * 64,
        intent_id="018f1e2d-3c4b-7a69-8f01-23456789abcd",
        leg_type=OrderLegType.ENTRY,
        leg_index=0,
        protection_generation=None,
        exit_attempt_sequence=None,
        action=SubmissionAction.CREATE,
        side=OrderSide.BUY,
        quantized_price=Decimal("123.4500"),
        quantized_quantity=Decimal("0.1200"),
    )


def test_canonical_tuple_is_rfc8785_utf8_with_order_and_explicit_nulls() -> None:
    canonical = canonical_submission_bytes(submission())

    assert canonical == (
        b'["LOGICAL_SUBMISSION_V1","testnet",'
        b'"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
        b'"018f1e2d-3c4b-7a69-8f01-23456789abcd","ENTRY",0,null,null,'
        b'"CREATE","BUY","123.45","0.12"]'
    )
    assert len(submission().canonical_tuple()) == 12
    assert submission().canonical_tuple()[6:8] == (None, None)


def test_golden_client_text_is_stable_and_within_gate_limit() -> None:
    client_text = logical_client_text(submission())

    assert client_text == "t-h1prmrhb2vg7h6ftceem37mejh3b"
    assert client_text.startswith("t-h1")
    assert len(client_text.removeprefix("t-")) == 28
    assert re.fullmatch(r"t-h1[a-z2-7]{26}", client_text)
    assert client_text == client_text.lower()


def test_market_order_keeps_explicit_null_price() -> None:
    canonical = canonical_submission_bytes(replace(submission(), quantized_price=None))

    assert canonical.endswith(b'"CREATE","BUY",null,"0.12"]')


def test_retry_number_is_not_part_of_the_submission_schema() -> None:
    assert "retry_number" not in {field.name for field in fields(LogicalSubmission)}
    assert b"retry" not in canonical_submission_bytes(submission())


def test_registry_reuses_mapping_only_for_identical_submission() -> None:
    registry = LogicalSubmissionRegistry()

    first = registry.register(submission())
    second = registry.register(submission())

    assert second is first
    assert first.full_hash == (
        "sha256:7c5913875537cfe2cc442337f61127d85a99fa854de3c27c8272e8a5789992b7"
    )


def test_registry_rejects_client_text_prefix_collision() -> None:
    common_prefix = bytes(range(17))

    def colliding_digest(canonical: bytes) -> bytes:
        tail = b"a" if b"first-intent" in canonical else b"b"
        return common_prefix + tail * 15

    registry = LogicalSubmissionRegistry(digest_fn=colliding_digest)
    registry.register(replace(submission(), intent_id="first-intent"))

    with pytest.raises(LogicalSubmissionCollisionError, match="client_text_collision"):
        registry.register(replace(submission(), intent_id="second-intent"))


def test_registry_rejects_full_hash_collision() -> None:
    registry = LogicalSubmissionRegistry(digest_fn=lambda _: b"x" * 32)
    registry.register(replace(submission(), intent_id="first-intent"))

    with pytest.raises(LogicalSubmissionCollisionError, match="full_hash_collision"):
        registry.register(replace(submission(), intent_id="second-intent"))
