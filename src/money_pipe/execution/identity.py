"""RFC 8785-compatible logical submission identities for Gate orders."""

import base64
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from threading import RLock

from money_pipe.config import Environment, is_canonical_sha256_reference
from money_pipe.domain.enums import OrderLegType, OrderSide, SubmissionAction
from money_pipe.domain.errors import (
    LogicalSubmissionCollisionError,
    LogicalSubmissionError,
)
from money_pipe.domain.values import canonical_decimal_text

LOGICAL_SUBMISSION_SCHEMA = "LOGICAL_SUBMISSION_V1"
DigestFunction = Callable[[bytes], bytes]


@dataclass(frozen=True, slots=True)
class LogicalSubmission:
    """All semantic fields that identify one venue submission."""

    environment: Environment
    hashed_subaccount: str
    intent_id: str
    leg_type: OrderLegType
    leg_index: int
    protection_generation: int | None
    exit_attempt_sequence: int | None
    action: SubmissionAction
    side: OrderSide
    quantized_price: Decimal | None
    quantized_quantity: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.environment, Environment):
            raise LogicalSubmissionError("environment_required")
        if not is_canonical_sha256_reference(self.hashed_subaccount):
            raise LogicalSubmissionError("canonical_hashed_subaccount_required")
        if not self.intent_id:
            raise LogicalSubmissionError("intent_id_required")
        if not isinstance(self.leg_type, OrderLegType):
            raise LogicalSubmissionError("leg_type_required")
        if not isinstance(self.action, SubmissionAction):
            raise LogicalSubmissionError("submission_action_required")
        if not isinstance(self.side, OrderSide):
            raise LogicalSubmissionError("order_side_required")
        _require_nonnegative_integer(self.leg_index, code="nonnegative_leg_index_required")
        _require_optional_nonnegative_integer(
            self.protection_generation,
            code="nonnegative_protection_generation_required",
        )
        _require_optional_nonnegative_integer(
            self.exit_attempt_sequence,
            code="nonnegative_exit_attempt_sequence_required",
        )
        if self.quantized_price is not None:
            _require_positive_decimal(
                self.quantized_price,
                code="positive_quantized_price_required",
            )
        _require_positive_decimal(
            self.quantized_quantity,
            code="positive_quantized_quantity_required",
        )

    def canonical_tuple(self) -> tuple[str | int | None, ...]:
        """Return the ordered LOGICAL_SUBMISSION_V1 tuple with explicit nulls."""
        return (
            LOGICAL_SUBMISSION_SCHEMA,
            self.environment.value,
            self.hashed_subaccount,
            self.intent_id,
            self.leg_type.value,
            self.leg_index,
            self.protection_generation,
            self.exit_attempt_sequence,
            self.action.value,
            self.side.value,
            None if self.quantized_price is None else canonical_decimal_text(self.quantized_price),
            canonical_decimal_text(self.quantized_quantity),
        )


@dataclass(frozen=True, slots=True)
class LogicalSubmissionIdentity:
    """Collision-checkable full mapping persisted for one logical tuple."""

    submission: LogicalSubmission
    canonical_bytes: bytes
    full_hash: str
    client_text: str


def canonical_submission_bytes(submission: LogicalSubmission) -> bytes:
    """Encode the primitive-only tuple using its RFC 8785 JSON representation."""
    if not isinstance(submission, LogicalSubmission):
        raise LogicalSubmissionError("logical_submission_required")
    return json.dumps(
        submission.canonical_tuple(),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def logical_client_text(submission: LogicalSubmission) -> str:
    """Map an ordinary submission to Gate's t-h1 plus 26-character token."""
    return _build_identity(submission, digest_fn=_sha256).client_text


class LogicalSubmissionRegistry:
    """In-memory port model that rejects full-hash and truncated-ID collisions."""

    __slots__ = ("_by_canonical", "_by_full_hash", "_by_text", "_digest_fn", "_lock")

    def __init__(self, digest_fn: DigestFunction | None = None) -> None:
        self._digest_fn = digest_fn or _sha256
        self._by_canonical: dict[bytes, LogicalSubmissionIdentity] = {}
        self._by_full_hash: dict[str, LogicalSubmissionIdentity] = {}
        self._by_text: dict[str, LogicalSubmissionIdentity] = {}
        self._lock = RLock()

    def register(self, submission: LogicalSubmission) -> LogicalSubmissionIdentity:
        """Reuse only an identical tuple; reject every ambiguous unique mapping."""
        canonical = canonical_submission_bytes(submission)
        with self._lock:
            if existing := self._by_canonical.get(canonical):
                return existing

            identity = _build_identity(submission, digest_fn=self._digest_fn)
            if identity.full_hash in self._by_full_hash:
                raise LogicalSubmissionCollisionError("full_hash_collision")
            if identity.client_text in self._by_text:
                raise LogicalSubmissionCollisionError("client_text_collision")

            self._by_canonical[canonical] = identity
            self._by_full_hash[identity.full_hash] = identity
            self._by_text[identity.client_text] = identity
            return identity


def _build_identity(
    submission: LogicalSubmission,
    *,
    digest_fn: DigestFunction,
) -> LogicalSubmissionIdentity:
    canonical = canonical_submission_bytes(submission)
    digest = digest_fn(canonical)
    if not isinstance(digest, bytes) or len(digest) != hashlib.sha256().digest_size:
        raise LogicalSubmissionError("sha256_digest_required")
    token = base64.b32encode(digest).decode("ascii").rstrip("=").lower()[:26]
    return LogicalSubmissionIdentity(
        submission=submission,
        canonical_bytes=canonical,
        full_hash=f"sha256:{digest.hex()}",
        client_text=f"t-h1{token}",
    )


def _sha256(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


def _require_nonnegative_integer(value: int, *, code: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LogicalSubmissionError(code)


def _require_optional_nonnegative_integer(value: int | None, *, code: str) -> None:
    if value is not None:
        _require_nonnegative_integer(value, code=code)


def _require_positive_decimal(value: Decimal, *, code: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise LogicalSubmissionError(code)
