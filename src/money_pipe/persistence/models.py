"""Core PostgreSQL rows and constraints for execution, provenance, audit, and outbox."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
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
from sqlalchemy.orm import Mapped, mapped_column, synonym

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
    target_revision: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )

    __table_args__ = (
        UniqueConstraint("intent_id", "leg_type", "leg_index", name="uq_order_leg_identity"),
        CheckConstraint(
            "leg_index >= 0 AND requested_quantity >= 0 AND filled_quantity >= 0 "
            "AND exited_quantity >= 0 AND owned_quantity >= 0",
            name="nonnegative_values",
        ),
        CheckConstraint(
            "(leg_type = 'TARGET' AND target_revision IS NOT NULL "
            "AND target_revision > 0) "
            "OR (leg_type <> 'TARGET' AND target_revision IS NULL)",
            name="target_revision",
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
    quantity_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    next_exit_sequence: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    active_stop_exchange_order_id: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("exchange_order.exchange_order_id", ondelete="RESTRICT"),
        nullable=True,
    )
    pending_stop_exchange_order_id: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("exchange_order.exchange_order_id", ondelete="RESTRICT"),
        nullable=True,
    )
    target_revision: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    target_state: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="NONE",
        server_default=text("'NONE'"),
    )
    target_sized_quantity: Mapped[Decimal] = mapped_column(
        AMOUNT,
        nullable=False,
        default=Decimal(0),
        server_default=text("0"),
    )
    updated_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)

    __table_args__ = (
        UniqueConstraint("intent_id", "generation", name="uq_protection_generation"),
        CheckConstraint(
            "generation >= 0 AND fencing_token >= 0 AND protected_quantity >= 0 "
            "AND stop_trigger > 0 AND next_exit_sequence >= 0",
            name="nonnegative_values",
        ),
        CheckConstraint(
            "quantity_unit IS NULL OR quantity_unit IN ('BASE_ASSET', 'CONTRACT')",
            name="quantity_unit",
        ),
        CheckConstraint(
            "target_revision >= 0 "
            "AND target_state IN ('NONE', 'CREATING', 'ACTIVE', 'DRAINING', 'CLOSED')",
            name="target_revision_state",
        ),
        CheckConstraint(
            "target_sized_quantity >= 0",
            name="target_sized_quantity",
        ),
    )


Index(
    "uq_active_protection_generation",
    ProtectionGenerationRow.intent_id,
    unique=True,
    postgresql_where=text("state NOT IN ('CLOSED', 'SUPERSEDED')"),
)


class GatePositionReceiptApplicationRow(Base):
    """Last authoritative Gate position receipt applied to one intent."""

    __tablename__ = "gate_position_receipt_application"

    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    market_type: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    venue_position_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    quantity_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    source_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    source_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    receipt_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    applied_target_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    applied_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "receipt_hash",
            name="uq_gate_position_receipt_hash",
        ),
        CheckConstraint(
            "environment IN ('TESTNET', 'LIVE')",
            name="environment",
        ),
        CheckConstraint(
            "market_type = 'PERPETUAL' AND quantity_unit = 'CONTRACT'",
            name="perpetual_contract",
        ),
        CheckConstraint(
            "side IN ('LONG', 'SHORT')",
            name="side",
        ),
        CheckConstraint(
            "venue_position_quantity >= 0 AND source_sequence >= 0 "
            "AND applied_target_revision >= 0",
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
    quantity_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    reduce_only: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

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
        CheckConstraint(
            "quantity_unit IS NULL OR quantity_unit IN ('BASE_ASSET', 'CONTRACT')",
            name="quantity_unit",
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
    requested_venue_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    quantity = synonym("requested_venue_quantity")
    venue_quantity_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    quanto_multiplier: Mapped[Decimal | None] = mapped_column(AMOUNT, nullable=True)
    venue_state: Mapped[str] = mapped_column(String(32), nullable=False)
    state = synonym("venue_state")
    cumulative_venue_fill: Mapped[Decimal] = mapped_column(
        AMOUNT,
        nullable=False,
        default=Decimal(0),
        server_default=text("0"),
    )
    finish_as: Mapped[str | None] = mapped_column(String(64), nullable=True)
    terminal_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    last_reconciled_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint("client_text", name="uq_exchange_order_client_text"),
        UniqueConstraint(
            "logical_submission_hash",
            name="uq_exchange_order_logical_hash",
        ),
        CheckConstraint(
            "requested_venue_quantity > 0 AND cumulative_venue_fill >= 0 AND version >= 0",
            name="positive_quantity_version",
        ),
        CheckConstraint(
            "venue_quantity_unit IS NULL "
            "OR venue_quantity_unit IN ('BASE_ASSET', 'CONTRACT')",
            name="quantity_unit",
        ),
        CheckConstraint(
            "(venue_quantity_unit <> 'BASE_ASSET' OR quanto_multiplier IS NULL "
            "OR quanto_multiplier = 1) "
            "AND (quanto_multiplier IS NULL OR quanto_multiplier > 0)",
            name="quantity_multiplier",
        ),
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
    venue_state: Mapped[str] = mapped_column(String(32), nullable=False)
    state = synonym("venue_state")
    cumulative_venue_fill: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    cumulative_fill = synonym("cumulative_venue_fill")
    evidence_source: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="POST_RESPONSE",
        server_default=text("'POST_RESPONSE'"),
    )
    result_hash: Mapped[str | None] = mapped_column(HASH, nullable=True)
    event_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "exchange_order_id",
            "exchange_update_id",
            "exchange_version",
            name="uq_exchange_order_update_version",
        ),
        UniqueConstraint(
            "exchange_order_id",
            "result_hash",
            name="uq_exchange_order_update_result_hash",
        ),
        CheckConstraint(
            "exchange_version >= 0 AND cumulative_venue_fill >= 0",
            name="nonnegative_values",
        ),
        CheckConstraint(
            "evidence_source IN ('POST_RESPONSE', 'AUTHORITATIVE_READ')",
            name="evidence_source",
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
    venue_quantity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    quantity = synonym("venue_quantity")
    quantity_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    quote_quantity: Mapped[Decimal | None] = mapped_column(AMOUNT, nullable=True)
    close_venue_quantity: Mapped[Decimal | None] = mapped_column(AMOUNT, nullable=True)
    liquidity_role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    settle_currency: Mapped[str | None] = mapped_column(String(32), nullable=True)
    fee_amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    fee_currency: Mapped[str] = mapped_column(String(32), nullable=False)
    point_fee_amount: Mapped[Decimal] = mapped_column(
        AMOUNT,
        nullable=False,
        default=Decimal(0),
        server_default=text("0"),
    )
    point_fee_currency: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gt_fee_amount: Mapped[Decimal] = mapped_column(
        AMOUNT,
        nullable=False,
        default=Decimal(0),
        server_default=text("0"),
    )
    gt_fee_currency: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rebate_amount: Mapped[Decimal] = mapped_column(
        AMOUNT,
        nullable=False,
        default=Decimal(0),
        server_default=text("0"),
    )
    rebate_currency: Mapped[str | None] = mapped_column(String(32), nullable=True)
    event_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    received_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "environment",
            "hashed_account",
            "gate_trade_id",
            name="uq_fill_venue_identity",
        ),
        CheckConstraint(
            "price > 0 AND venue_quantity > 0 "
            "AND (quote_quantity IS NULL OR quote_quantity >= 0) "
            "AND (close_venue_quantity IS NULL OR close_venue_quantity >= 0)",
            name="positive_price_quantity",
        ),
        CheckConstraint(
            "quantity_unit IS NULL OR quantity_unit IN ('BASE_ASSET', 'CONTRACT')",
            name="quantity_unit",
        ),
        CheckConstraint(
            "point_fee_amount >= 0 AND gt_fee_amount >= 0 AND rebate_amount >= 0",
            name="nonnegative_costs",
        ),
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
    exchange_order_id: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("exchange_order.exchange_order_id", ondelete="RESTRICT"),
        nullable=True,
    )
    submission_sequence: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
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
    request_started_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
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
            "live_epoch >= 0 AND risk_policy_epoch >= 0 AND fencing_token >= 0 "
            "AND attempt >= 0 AND submission_sequence >= 0",
            name="nonnegative_epochs",
        ),
    )


Index(
    "ix_outbox_dispatchable",
    OutboxMessageRow.state,
    OutboxMessageRow.next_retry_at,
)
Index(
    "uq_outbox_gate_exchange_order",
    OutboxMessageRow.exchange_order_id,
    unique=True,
    postgresql_where=text("kind = 'GATE_ORDER'"),
)
Index(
    "uq_outbox_gate_submission_sequence",
    OutboxMessageRow.intent_id,
    OutboxMessageRow.submission_sequence,
    unique=True,
    postgresql_where=text("kind = 'GATE_ORDER'"),
)
Index(
    "ix_outbox_intent_submission",
    OutboxMessageRow.intent_id,
    OutboxMessageRow.submission_sequence,
    OutboxMessageRow.state,
)


class ManualOrderPayloadRow(Base):
    __tablename__ = "manual_order_payload"

    payload_ref: Mapped[str] = mapped_column(String(180), primary_key=True)
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    payload_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    canonical_payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)


class RiskReservationRow(Base):
    __tablename__ = "risk_reservation"

    reservation_id: Mapped[str] = mapped_column(ID, primary_key=True)
    intent_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    preview_id: Mapped[str] = mapped_column(ID, nullable=False, unique=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    market_type: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_key: Mapped[str] = mapped_column(String(64), nullable=False)
    planned_loss: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    gap_stressed_loss: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    spot_budget: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    futures_margin: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    futures_notional: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    leverage: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "environment IN ('TESTNET', 'LIVE')",
            name="environment",
        ),
        CheckConstraint(
            "market_type IN ('SPOT', 'PERPETUAL')",
            name="market_type",
        ),
        CheckConstraint(
            "state IN ('ACTIVE', 'SUBMITTED', 'RELEASED')",
            name="state",
        ),
        CheckConstraint(
            "planned_loss >= 0 AND gap_stressed_loss >= 0 AND spot_budget >= 0 "
            "AND futures_margin >= 0 AND futures_notional >= 0 AND leverage > 0",
            name="nonnegative_exposure",
        ),
    )


Index(
    "uq_active_risk_reservation_owner",
    RiskReservationRow.environment,
    RiskReservationRow.hashed_account,
    RiskReservationRow.market_type,
    RiskReservationRow.owner_key,
    unique=True,
    postgresql_where=text("state IN ('ACTIVE', 'SUBMITTED')"),
)
Index(
    "ix_active_risk_reservation_account",
    RiskReservationRow.environment,
    RiskReservationRow.hashed_account,
    RiskReservationRow.state,
)


class TelegramUpdateReceiptRow(Base):
    __tablename__ = "telegram_update_receipt"

    receipt_id: Mapped[str] = mapped_column(ID, primary_key=True)
    update_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    update_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    callback_query_id: Mapped[str | None] = mapped_column(HASH, nullable=True, unique=True)
    telegram_receipt_ref: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    principal_ref: Mapped[str] = mapped_column(HASH, nullable=False)
    chat_ref: Mapped[str] = mapped_column(HASH, nullable=False)
    processing_state: Mapped[str] = mapped_column(String(32), nullable=False)
    received_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    committed_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)

    __table_args__ = (
        CheckConstraint("update_id >= 0", name="nonnegative_update_id"),
        CheckConstraint(
            "callback_query_id IS NULL "
            "OR callback_query_id ~ '^sha256:[0-9a-f]{64}$'",
            name="callback_query_ref",
        ),
        CheckConstraint(
            "processing_state IN "
            "('RECEIVED', 'REJECTED', 'PREVIEW_ISSUED', 'INTENT_PERSISTED')",
            name="processing_state",
        ),
        CheckConstraint(
            "(processing_state = 'RECEIVED' AND committed_at IS NULL) "
            "OR (processing_state <> 'RECEIVED' AND committed_at IS NOT NULL)",
            name="committed_state",
        ),
    )


class ManualPreviewRow(Base):
    __tablename__ = "manual_preview"

    preview_id: Mapped[str] = mapped_column(ID, primary_key=True)
    telegram_receipt_ref: Mapped[str] = mapped_column(
        HASH,
        ForeignKey(
            "telegram_update_receipt.telegram_receipt_ref",
            ondelete="RESTRICT",
        ),
        nullable=False,
        unique=True,
    )
    preview_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    parser_result_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    canonical_preview: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    execution_attestation_id: Mapped[str] = mapped_column(HASH, nullable=False)
    live_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    risk_policy_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    principal_ref: Mapped[str] = mapped_column(HASH, nullable=False)
    chat_ref: Mapped[str] = mapped_column(HASH, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "live_epoch >= 0 AND risk_policy_epoch >= 0",
            name="nonnegative_epochs",
        ),
        CheckConstraint("expires_at > created_at", name="positive_ttl"),
    )


class ManualConfirmationRow(Base):
    __tablename__ = "manual_confirmation"

    confirmation_id: Mapped[str] = mapped_column(ID, primary_key=True)
    preview_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("manual_preview.preview_id", ondelete="RESTRICT"),
        nullable=False,
    )
    nonce_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    telegram_receipt_ref: Mapped[str] = mapped_column(
        HASH,
        ForeignKey(
            "telegram_update_receipt.telegram_receipt_ref",
            ondelete="RESTRICT",
        ),
        nullable=False,
        unique=True,
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    intent_id: Mapped[str | None] = mapped_column(
        ID,
        ForeignKey("order_intent.intent_id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )
    expires_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    version: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    __table_args__ = (
        UniqueConstraint(
            "preview_id",
            "nonce_hash",
            name="uq_manual_confirmation_preview_nonce",
        ),
        CheckConstraint(
            "state IN ('PENDING', 'CONSUMED', 'EXPIRED', 'INVALIDATED')",
            name="state",
        ),
        CheckConstraint(
            "expires_at > created_at AND version >= 0",
            name="positive_ttl_version",
        ),
        CheckConstraint(
            "(state = 'CONSUMED' AND consumed_at IS NOT NULL AND intent_id IS NOT NULL) "
            "OR (state <> 'CONSUMED' AND consumed_at IS NULL AND intent_id IS NULL)",
            name="consumption_state",
        ),
    )


class ExecutionControlRow(Base):
    __tablename__ = "execution_control"

    execution_control_id: Mapped[str] = mapped_column(ID, primary_key=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    execution_attestation_id: Mapped[str] = mapped_column(HASH, nullable=False)
    live_state: Mapped[str] = mapped_column(String(16), nullable=False)
    live_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    risk_policy_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    incident_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "environment",
            "hashed_account",
            name="uq_execution_control_account",
        ),
        CheckConstraint(
            "environment IN ('TESTNET', 'LIVE')",
            name="environment",
        ),
        CheckConstraint(
            "state IN ('RUNNING', 'PAUSE_NEW_EXPOSURE', 'LATCHED_CRITICAL')",
            name="state",
        ),
        CheckConstraint(
            "live_epoch >= 0 AND risk_policy_epoch >= 0 "
            "AND incident_epoch >= 0 AND version >= 0",
            name="nonnegative_epochs",
        ),
    )


class ExecutionIncidentRow(Base):
    __tablename__ = "execution_incident"

    incident_id: Mapped[str] = mapped_column(ID, primary_key=True)
    execution_control_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("execution_control.execution_control_id", ondelete="RESTRICT"),
        nullable=False,
    )
    correlation_ref: Mapped[str] = mapped_column(HASH, nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    opened_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "execution_control_id",
            "correlation_ref",
            "reason",
            name="uq_execution_incident_identity",
        ),
        CheckConstraint("state IN ('OPEN', 'RESOLVED')", name="state"),
        CheckConstraint(
            "(state = 'OPEN' AND resolved_at IS NULL) "
            "OR (state = 'RESOLVED' AND resolved_at IS NOT NULL "
            "AND resolved_at >= opened_at)",
            name="resolution_state",
        ),
    )


class PromotionEvidenceSnapshotRow(Base):
    """Canonical authoritative evidence retained before a decision is accepted."""

    __tablename__ = "promotion_evidence_snapshot"

    evidence_hash: Mapped[str] = mapped_column(HASH, primary_key=True)
    evidence_type: Mapped[str] = mapped_column(String(32), nullable=False)
    canonical_json: Mapped[str] = mapped_column(Text, nullable=False)
    dataset_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    strategy_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    risk_policy_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    scorecard_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)


class PromotionSecurityStateRow(Base):
    """Account-scoped promotion/step-up state synchronized with send fencing."""

    __tablename__ = "promotion_security_state"

    promotion_security_state_id: Mapped[str] = mapped_column(ID, primary_key=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    state_json: Mapped[str] = mapped_column(Text, nullable=False)
    live_state: Mapped[str] = mapped_column(String(16), nullable=False)
    execution_attestation_id: Mapped[str] = mapped_column(HASH, nullable=False)
    live_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    risk_policy_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "environment",
            "hashed_account",
            name="uq_promotion_security_state_account",
        ),
        CheckConstraint(
            "environment IN ('TESTNET', 'LIVE')",
            name="environment",
        ),
        CheckConstraint(
            "live_state IN ('locked', 'candidate', 'unlocked', 'latched')",
            name="live_state",
        ),
        CheckConstraint(
            "live_epoch >= 0 AND risk_policy_epoch >= 0 AND version >= 0",
            name="nonnegative_epochs",
        ),
    )


class LiveActivationCandidateRow(Base):
    """Immutable LIVE candidate retained with its exact one-use authorization."""

    __tablename__ = "live_activation_candidate"

    activation_hash: Mapped[str] = mapped_column(HASH, primary_key=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    candidate_json: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    promotion_decision_hash: Mapped[str] = mapped_column(
        HASH,
        ForeignKey(
            "durable_promotion_decision.decision_hash",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    authorization_challenge_hash: Mapped[str] = mapped_column(
        HASH,
        nullable=False,
    )
    prior_candidate_hash: Mapped[str | None] = mapped_column(HASH, nullable=True)
    live_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    risk_policy_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "authorization_challenge_hash",
            name="uq_live_activation_candidate_step_up",
        ),
        UniqueConstraint(
            "environment",
            "hashed_account",
            "activation_hash",
            name="uq_live_activation_candidate_account",
        ),
        UniqueConstraint(
            "environment",
            "hashed_account",
            "authorization_challenge_hash",
            "activation_hash",
            name="uq_live_activation_candidate_consumption_binding",
        ),
        ForeignKeyConstraint(
            (
                "environment",
                "hashed_account",
                "prior_candidate_hash",
            ),
            (
                "live_activation_candidate.environment",
                "live_activation_candidate.hashed_account",
                "live_activation_candidate.activation_hash",
            ),
            name="fk_live_activation_candidate_prior_account",
            ondelete="RESTRICT",
        ),
        CheckConstraint("environment = 'LIVE'", name="live_only"),
        CheckConstraint(
            "kind IN ('AUTOMATED', 'MANUAL')",
            name="activation_kind",
        ),
        CheckConstraint(
            "live_epoch >= 0 AND risk_policy_epoch >= 0",
            name="nonnegative_epochs",
        ),
    )


class LiveActivationCurrentRow(Base):
    """One account-scoped projection of the current durable LIVE candidate."""

    __tablename__ = "live_activation_current"

    live_activation_current_id: Mapped[str] = mapped_column(ID, primary_key=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    activation_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "environment",
            "hashed_account",
            name="uq_live_activation_current_account",
        ),
        UniqueConstraint(
            "activation_hash",
            name="uq_live_activation_current_activation",
        ),
        ForeignKeyConstraint(
            ("environment", "hashed_account", "activation_hash"),
            (
                "live_activation_candidate.environment",
                "live_activation_candidate.hashed_account",
                "live_activation_candidate.activation_hash",
            ),
            name="fk_live_activation_current_candidate_account",
            ondelete="RESTRICT",
        ),
        CheckConstraint("environment = 'LIVE'", name="live_only"),
        CheckConstraint("version >= 0", name="nonnegative_version"),
    )


class LiveActivationStepUpConsumptionRow(Base):
    """Globally one-use step-up challenge committed with one LIVE candidate."""

    __tablename__ = "live_activation_step_up_consumption"

    authorization_challenge_hash: Mapped[str] = mapped_column(
        HASH,
        primary_key=True,
    )
    activation_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    hashed_account: Mapped[str] = mapped_column(HASH, nullable=False)
    consumed_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "activation_hash",
            name="uq_live_activation_step_up_candidate",
        ),
        ForeignKeyConstraint(
            (
                "environment",
                "hashed_account",
                "authorization_challenge_hash",
                "activation_hash",
            ),
            (
                "live_activation_candidate.environment",
                "live_activation_candidate.hashed_account",
                "live_activation_candidate.authorization_challenge_hash",
                "live_activation_candidate.activation_hash",
            ),
            name="fk_live_activation_step_up_candidate_binding",
            ondelete="RESTRICT",
        ),
        CheckConstraint("environment = 'LIVE'", name="live_only"),
    )


class ControlStepUpConsumptionRow(Base):
    """Account-locked challenge and callback consumption for control mutations."""

    __tablename__ = "control_step_up_consumption"

    challenge_ref: Mapped[str] = mapped_column(HASH, primary_key=True)
    callback_ref_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    promotion_security_state_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey(
            "promotion_security_state.promotion_security_state_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    execution_control_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey(
            "execution_control.execution_control_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    incident_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    audit_head: Mapped[str] = mapped_column(HASH, nullable=False)
    event_watermark: Mapped[str] = mapped_column(HASH, nullable=False)
    context_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    verified_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    consumed_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "callback_ref_hash",
            name="uq_control_step_up_consumption_callback",
        ),
        CheckConstraint(
            "operation IN ('RESUME', 'EMERGENCY_FLATTEN', 'LIVE_UNLOCK')",
            name="operation",
        ),
        CheckConstraint("incident_epoch >= 0", name="nonnegative_incident_epoch"),
    )


class HoldoutConsumptionRow(Base):
    """Append-only one-time holdout reveal bound to all promotion identities."""

    __tablename__ = "holdout_consumption"

    evaluation_id: Mapped[str] = mapped_column(HASH, primary_key=True)
    dataset_id: Mapped[str] = mapped_column(HASH, nullable=False)
    holdout_start: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    holdout_end: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    candidate_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    risk_policy_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    completed_trades: Mapped[int] = mapped_column(Integer, nullable=False)
    minimum_trades: Mapped[int] = mapped_column(Integer, nullable=False)
    receipt_hash: Mapped[str] = mapped_column(HASH, nullable=False, unique=True)
    consumed_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "dataset_id",
            "holdout_start",
            "holdout_end",
            name="uq_holdout_consumption_dataset_interval",
        ),
        CheckConstraint(
            "holdout_end > holdout_start",
            name="positive_holdout_range",
        ),
        CheckConstraint(
            "minimum_trades > 0 AND completed_trades >= minimum_trades",
            name="completed_trade_minimum",
        ),
    )


class TrialRegistrySnapshotRow(Base):
    """Immutable append-only registry state retained for restart replay."""

    __tablename__ = "trial_registry_snapshot"

    sequence_hash: Mapped[str] = mapped_column(HASH, primary_key=True)
    registry_key: Mapped[str] = mapped_column(HASH, nullable=False)
    previous_sequence_hash: Mapped[str | None] = mapped_column(
        HASH,
        ForeignKey(
            "trial_registry_snapshot.sequence_hash",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    canonical_json: Mapped[str] = mapped_column(Text, nullable=False)
    matrix_hash: Mapped[str | None] = mapped_column(HASH, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    retained_until: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "registry_key",
            "event_count",
            name="uq_trial_registry_snapshot_sequence",
        ),
        UniqueConstraint(
            "registry_key",
            "previous_sequence_hash",
            name="uq_trial_registry_snapshot_parent",
        ),
        CheckConstraint(
            "event_count > 0",
            name="positive_event_count",
        ),
        CheckConstraint(
            "retained_until > created_at",
            name="positive_retention",
        ),
    )


class DurablePromotionDecisionRow(Base):
    """Full content-addressed decision bound to its evidence snapshot."""

    __tablename__ = "durable_promotion_decision"

    decision_hash: Mapped[str] = mapped_column(HASH, primary_key=True)
    evidence_hash: Mapped[str] = mapped_column(
        HASH,
        ForeignKey(
            "promotion_evidence_snapshot.evidence_hash",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    canonical_json: Mapped[str] = mapped_column(Text, nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    eligible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    execution_attestation_id: Mapped[str | None] = mapped_column(HASH, nullable=True)
    live_epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    risk_policy_epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    decided_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)


class AutomationActivationRow(Base):
    """Immutable testnet activation and the artifact required for replay."""

    __tablename__ = "automation_activation"

    activation_hash: Mapped[str] = mapped_column(HASH, primary_key=True)
    artifact_hash: Mapped[str] = mapped_column(HASH, nullable=False)
    artifact_json: Mapped[str] = mapped_column(Text, nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    promotion_decision_hash: Mapped[str] = mapped_column(
        HASH,
        ForeignKey(
            "durable_promotion_decision.decision_hash",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    execution_attestation_id: Mapped[str] = mapped_column(HASH, nullable=False)
    live_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    risk_policy_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    activated_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    rollback: Mapped[bool] = mapped_column(Boolean, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "environment = 'TESTNET'",
            name="testnet_only",
        ),
        CheckConstraint(
            "live_epoch >= 0 AND risk_policy_epoch >= 0",
            name="nonnegative_epochs",
        ),
    )


class AutomationTransitionRow(Base):
    """Durable desired-state command, safe to replay after a crash."""

    __tablename__ = "automation_transition"

    transition_ref: Mapped[str] = mapped_column(HASH, primary_key=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    activation_hash: Mapped[str | None] = mapped_column(
        HASH,
        ForeignKey("automation_activation.activation_hash", ondelete="RESTRICT"),
        nullable=True,
    )
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "environment = 'TESTNET'",
            name="testnet_only",
        ),
        CheckConstraint(
            "state IN ('REQUESTED', 'APPLIED')",
            name="state",
        ),
        CheckConstraint(
            "(state = 'REQUESTED' AND applied_at IS NULL) "
            "OR (state = 'APPLIED' AND applied_at IS NOT NULL)",
            name="application_state",
        ),
    )


class AutomationLifecycleRow(Base):
    """Append-only applied transition used for audit and restart diagnostics."""

    __tablename__ = "automation_lifecycle"

    lifecycle_ref: Mapped[str] = mapped_column(HASH, primary_key=True)
    transition_ref: Mapped[str] = mapped_column(
        HASH,
        ForeignKey("automation_transition.transition_ref", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    activation_hash: Mapped[str | None] = mapped_column(HASH, nullable=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AutomationDesiredStateRow(Base):
    """One durable projection consumed by every scheduler recreation."""

    __tablename__ = "automation_desired_state"

    environment: Mapped[str] = mapped_column(String(16), primary_key=True)
    activation_hash: Mapped[str | None] = mapped_column(
        HASH,
        ForeignKey("automation_activation.activation_hash", ondelete="RESTRICT"),
        nullable=True,
    )
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "environment = 'TESTNET'",
            name="testnet_only",
        ),
        CheckConstraint("version >= 0", name="nonnegative_version"),
    )


class OrderReconciliationRow(Base):
    __tablename__ = "order_reconciliation"

    exchange_order_id: Mapped[str] = mapped_column(
        ID,
        ForeignKey("exchange_order.exchange_order_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    next_poll_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(200), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    fencing_token: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    fill_stable_after: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    last_snapshot_hash: Mapped[str | None] = mapped_column(HASH, nullable=True)
    same_snapshot_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    last_error_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTC_TIME, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTC_TIME, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "fencing_token >= 0 AND same_snapshot_count >= 0",
            name="nonnegative_fence_count",
        ),
        CheckConstraint(
            "(lease_owner IS NULL AND lease_until IS NULL) "
            "OR (lease_owner IS NOT NULL AND lease_until IS NOT NULL)",
            name="lease_pair",
        ),
        CheckConstraint(
            "(completed_at IS NULL) OR "
            "(next_poll_at IS NULL AND lease_owner IS NULL AND lease_until IS NULL)",
            name="completion_state",
        ),
    )


Index(
    "ix_order_reconciliation_due",
    OrderReconciliationRow.next_poll_at,
    unique=False,
    postgresql_where=text("completed_at IS NULL"),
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
        "automation_activation",
        "automation_desired_state",
        "automation_lifecycle",
        "automation_transition",
        "control_step_up_consumption",
        "dataset_snapshot",
        "durable_promotion_decision",
        "execution_control",
        "execution_incident",
        "exchange_order",
        "exchange_order_update",
        "exit_attempt",
        "fill",
        "gate_position_receipt_application",
        "holdout_consumption",
        "live_activation_candidate",
        "live_activation_current",
        "live_activation_step_up_consumption",
        "manual_confirmation",
        "order_intent",
        "order_leg",
        "order_reconciliation",
        "outbox_message",
        "manual_order_payload",
        "manual_preview",
        "risk_reservation",
        "owned_quantity_ledger",
        "promotion_decision",
        "promotion_evidence_snapshot",
        "promotion_security_state",
        "protection_generation",
        "redacted_payload",
        "risk_policy_version",
        "scorecard",
        "strategy_version",
        "telegram_update_receipt",
        "tombstone",
        "trial_registry_snapshot",
    }
)
