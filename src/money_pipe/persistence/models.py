"""Core PostgreSQL rows and constraints for execution, provenance, audit, and outbox."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from money_pipe.persistence.base import Base

ID = Uuid(as_uuid=False)
HASH = String(71)
AMOUNT = Numeric(38, 18, asdecimal=True)
UTC_TIME = DateTime(timezone=True)


class DatasetSnapshotRow(Base):
    __tablename__ = "dataset_snapshot"

    dataset_snapshot_id: Mapped[str] = mapped_column(ID, primary_key=True)
    content_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    manifest_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    available_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)


class StrategyVersionRow(Base):
    __tablename__ = "strategy_version"

    strategy_version_id: Mapped[str] = mapped_column(ID, primary_key=True)
    content_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    artifact_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)


class RiskPolicyVersionRow(Base):
    __tablename__ = "risk_policy_version"

    risk_policy_id: Mapped[str] = mapped_column(ID, primary_key=True)
    content_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "environment IN ('TESTNET', 'LIVE')",
            name="environment",
        ),
    )


class ScorecardRow(Base):
    __tablename__ = "scorecard"

    scorecard_id: Mapped[str] = mapped_column(ID, primary_key=True)
    dataset_snapshot_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("dataset_snapshot.dataset_snapshot_id", ondelete="RESTRICT"),
        nullable=False,
    )
    strategy_version_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("strategy_version.strategy_version_id", ondelete="RESTRICT"),
        nullable=False,
    )
    risk_policy_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("risk_policy_version.risk_policy_id", ondelete="RESTRICT"),
        nullable=False,
    )
    formula_version: Mapped[str] = mapped_column(String(32), nullable=False)
    content_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    score: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)


class PromotionDecisionRow(Base):
    __tablename__ = "promotion_decision"

    promotion_decision_id: Mapped[str] = mapped_column(ID, primary_key=True)
    scorecard_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("scorecard.scorecard_id", ondelete="RESTRICT"),
        nullable=False,
    )
    decision_type: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    execution_attestation_id: Mapped[str] = mapped_column(HASH, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)


class OrderIntentRow(Base):
    __tablename__ = "order_intent"

    intent_id: Mapped[str] = mapped_column(ID, primary_key=True)
    correlation_id: Mapped[str] = mapped_column(ID, nullable=False, unique=True)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    market_type: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    base_asset: Mapped[str | None] = mapped_column(String(32), nullable=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="PERSISTED")
    budget_usdt: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    planned_loss: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    strategy_version_id: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("strategy_version.strategy_version_id", ondelete="RESTRICT"),
        nullable=True,
    )
    dataset_snapshot_id: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("dataset_snapshot.dataset_snapshot_id", ondelete="RESTRICT"),
        nullable=True,
    )
    risk_policy_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("risk_policy_version.risk_policy_id", ondelete="RESTRICT"),
        nullable=False,
    )
    execution_attestation_id: Mapped[str] = mapped_column(HASH, nullable=False)
    live_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    risk_policy_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "source_type IN ('MANUAL', 'AUTOMATED')",
            name="source_type",
        ),
        CheckConstraint(
            "environment IN ('TESTNET', 'LIVE')",
            name="environment",
        ),
        CheckConstraint(
            "market_type IN ('SPOT', 'PERPETUAL')",
            name="market_type",
        ),
        CheckConstraint(
            "direction IN ('LONG', 'SHORT')",
            name="direction",
        ),
        CheckConstraint(
            "source_type <> 'AUTOMATED' OR "
            "(strategy_version_id IS NOT NULL AND dataset_snapshot_id IS NOT NULL)",
            name="automated_provenance",
        ),
        CheckConstraint(
            "market_type <> 'SPOT' OR base_asset IS NOT NULL",
            name="spot_base_asset",
        ),
        CheckConstraint(
            "live_epoch >= 0 AND risk_policy_epoch >= 0 AND version >= 0",
            name="nonnegative_epochs",
        ),
        CheckConstraint(
            "budget_usdt >= 0 AND planned_loss >= 0",
            name="nonnegative_amounts",
        ),
    )


ACTIVE_INTENT_STATES = (
    "PERSISTED",
    "SUBMITTING",
    "WORKING",
    "PARTIALLY_FILLED",
    "CANCELLING",
    "EXITING",
    "PAUSED",
    "LATCHED_CRITICAL",
)
_ACTIVE_STATE_SQL = ", ".join(f"'{state}'" for state in ACTIVE_INTENT_STATES)

Index(
    "uq_active_spot_owner",
    OrderIntentRow.environment,
    OrderIntentRow.hashed_account,
    OrderIntentRow.base_asset,
    unique=True,
    postgresql_where=text(f"market_type = 'SPOT' AND state IN ({_ACTIVE_STATE_SQL})"),
)
Index(
    "uq_active_perpetual_owner",
    OrderIntentRow.environment,
    OrderIntentRow.hashed_account,
    OrderIntentRow.symbol,
    unique=True,
    postgresql_where=text(f"market_type = 'PERPETUAL' AND state IN ({_ACTIVE_STATE_SQL})"),
)


class OrderLegRow(Base):
    __tablename__ = "order_leg"

    leg_id: Mapped[str] = mapped_column(ID, primary_key=True)
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    leg_type: Mapped[str] = mapped_column(String(32), nullable=False)
    leg_index: Mapped[int] = mapped_column(Integer, nullable=False)
    requested_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    filled_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    exited_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    owned_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        UniqueConstraint("intent_id", "leg_type", "leg_index", name="uq_order_leg_identity"),
        CheckConstraint(
            "leg_index >= 0 AND requested_quantity >= 0 AND filled_quantity >= 0 "
            "AND exited_quantity >= 0 AND owned_quantity >= 0",
            name="nonnegative_values",
        ),
    )


class ProtectionGenerationRow(Base):
    __tablename__ = "protection_generation"

    protection_generation_id: Mapped[str] = mapped_column(ID, primary_key=True)
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    owner_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    protected_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    stop_trigger: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)

    __table_args__ = (
        UniqueConstraint("intent_id", "generation", name="uq_protection_generation"),
        CheckConstraint(
            "generation >= 0 AND fencing_token >= 0 AND protected_quantity >= 0 "
            "AND stop_trigger > 0",
            name="nonnegative_values",
        ),
    )


class ExitAttemptRow(Base):
    __tablename__ = "exit_attempt"

    exit_attempt_id: Mapped[str] = mapped_column(ID, primary_key=True)
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    protection_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    authoritative_owned_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    requested_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(HASH, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "intent_id",
            "protection_generation",
            "sequence",
            name="uq_exit_attempt_sequence",
        ),
        CheckConstraint(
            "protection_generation >= 0 AND sequence >= 0 "
            "AND authoritative_owned_quantity >= 0 AND requested_quantity >= 0",
            name="nonnegative_values",
        ),
    )


Index(
    "uq_open_fenced_close_per_intent",
    ExitAttemptRow.intent_id,
    unique=True,
    postgresql_where=text("state = 'OPEN'"),
)


class ExchangeOrderRow(Base):
    __tablename__ = "exchange_order"

    exchange_order_id: Mapped[str] = mapped_column(ID, primary_key=True)
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    leg_id: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("order_leg.leg_id", ondelete="RESTRICT"),
        nullable=True,
    )
    exit_attempt_id: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("exit_attempt.exit_attempt_id", ondelete="RESTRICT"),
        nullable=True,
    )
    client_text: Mapped[str] = mapped_column(String(30), nullable=False)
    logical_submission_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    logical_submission_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    gate_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    price: Mapped[Decimal | None] = mapped_column(AMOUNT, nullable=True)
    quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint("client_text", name="uq_exchange_order_client_text"),
        UniqueConstraint(
            "logical_submission_hash",
            name="uq_exchange_order_logical_hash",
        ),
        CheckConstraint("quantity > 0 AND version >= 0", name="positive_quantity_version"),
    )


class ExchangeOrderUpdateRow(Base):
    __tablename__ = "exchange_order_update"

    order_update_id: Mapped[str] = mapped_column(ID, primary_key=True)
    exchange_order_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("exchange_order.exchange_order_id", ondelete="RESTRICT"),
        nullable=False,
    )
    exchange_update_id: Mapped[str] = mapped_column(String(128), nullable=False)
    exchange_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    cumulative_fill: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    event_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "exchange_order_id",
            "exchange_update_id",
            "exchange_version",
            name="uq_exchange_order_update_version",
        ),
        CheckConstraint(
            "exchange_version >= 0 AND cumulative_fill >= 0",
            name="nonnegative_values",
        ),
    )


class FillRow(Base):
    __tablename__ = "fill"

    fill_id: Mapped[str] = mapped_column(ID, primary_key=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    gate_trade_id: Mapped[str] = mapped_column(String(128), nullable=False)
    exchange_order_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("exchange_order.exchange_order_id", ondelete="RESTRICT"),
        nullable=False,
    )
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    price: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    fee_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    fee_currency: Mapped[str] = mapped_column(String(32), nullable=False)
    event_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    received_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "environment",
            "hashed_account",
            "gate_trade_id",
            name="uq_fill_venue_identity",
        ),
        CheckConstraint("price > 0 AND quantity > 0", name="positive_price_quantity"),
    )


class OwnedQuantityLedgerRow(Base):
    __tablename__ = "owned_quantity_ledger"

    ledger_entry_id: Mapped[str] = mapped_column(ID, primary_key=True)
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(String(128), nullable=False)
    signed_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    currency: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "intent_id",
            "source_kind",
            "source_id",
            name="uq_owned_ledger_source",
        ),
        CheckConstraint("signed_quantity <> 0", name="nonzero_quantity"),
    )


class OutboxMessageRow(Base):
    __tablename__ = "outbox_message"

    outbox_id: Mapped[str] = mapped_column(ID, primary_key=True)
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_ref: Mapped[str] = mapped_column(String(180), nullable=False)
    exposure_increasing: Mapped[bool] = mapped_column(Boolean, nullable=False)
    execution_attestation_id: Mapped[str] = mapped_column(HASH, nullable=False)
    live_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    risk_policy_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    claim_owner: Mapped[str | None] = mapped_column(String(200), nullable=True)
    fencing_token: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    claim_until: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    attempt: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    next_retry_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    fixed_request_expiry: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    acked_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    external_reference: Mapped[str | None] = mapped_column(String(180), nullable=True)
    poison_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_outbox_idempotency_key"),
        CheckConstraint(
            "state IN ('PENDING', 'CLAIMED', 'UNKNOWN_IN_FLIGHT', 'ACKED', 'POISON')",
            name="state",
        ),
        CheckConstraint(
            "live_epoch >= 0 AND risk_policy_epoch >= 0 AND fencing_token >= 0 AND attempt >= 0",
            name="nonnegative_epochs",
        ),
    )


Index(
    "ix_outbox_dispatchable",
    OutboxMessageRow.state,
    OutboxMessageRow.next_retry_at,
)


class RedactedPayloadRow(Base):
    __tablename__ = "redacted_payload"

    payload_id: Mapped[str] = mapped_column(ID, primary_key=True)
    source_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    redacted_canonical_text: Mapped[str] = mapped_column(Text, nullable=False)
    redaction_version: Mapped[str] = mapped_column(String(32), nullable=False)
    received_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    tombstoned_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)

    __table_args__ = (CheckConstraint("expires_at > received_at", name="positive_ttl"),)


class AuditEventRow(Base):
    __tablename__ = "audit_event"

    audit_event_id: Mapped[str] = mapped_column(ID, primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    previous_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    event_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_ref: Mapped[str] = mapped_column(String(180), nullable=False)
    redacted_payload_ref: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("redacted_payload.payload_id", ondelete="RESTRICT"),
        nullable=True,
    )
    source_hash: Mapped[str | None] = mapped_column(HASH, nullable=True)
    causal_parent_refs: Mapped[list[str]] = mapped_column(ARRAY(HASH), nullable=False)
    evidence_refs: Mapped[list[str]] = mapped_column(ARRAY(HASH), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)


class TombstoneRow(Base):
    __tablename__ = "tombstone"

    tombstone_id: Mapped[str] = mapped_column(ID, primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    previous_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    tombstone_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    payload_ref: Mapped[str] = mapped_column(ID, nullable=False)
    payload_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    deletion_reason: Mapped[str] = mapped_column(String(64), nullable=False)
    deleted_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (UniqueConstraint("payload_ref", name="uq_tombstone_payload_ref"),)


class AuditAnchorRow(Base):
    __tablename__ = "audit_anchor"

    audit_anchor_id: Mapped[str] = mapped_column(ID, primary_key=True)
    audit_head: Mapped[str] = mapped_column(HASH, nullable=False)
    tombstone_catalog_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    worm_confirmation_ref: Mapped[str] = mapped_column(String(180), nullable=False, unique=True)
    confirmed_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "audit_head",
            "tombstone_catalog_hash",
            name="uq_audit_anchor_heads",
        ),
    )


CORE_TABLE_NAMES = frozenset(
    {
        "audit_anchor",
        "audit_event",
        "dataset_snapshot",
        "exchange_order",
        "exchange_order_update",
        "exit_attempt",
        "fill",
        "order_intent",
        "order_leg",
        "outbox_message",
        "owned_quantity_ledger",
        "promotion_decision",
        "protection_generation",
        "redacted_payload",
        "risk_policy_version",
        "scorecard",
        "strategy_version",
        "tombstone",
    }
)
