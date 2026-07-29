"""Static PostgreSQL schema contract for durable trading authority."""

import hashlib
from pathlib import Path

from sqlalchemy import CheckConstraint, DateTime, Float, Index, Numeric, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from money_pipe.persistence.base import Base
from money_pipe.persistence.models import CORE_TABLE_NAMES

MIGRATIONS = Path(__file__).parents[3] / "alembic" / "versions"
FROZEN_0001_SHA256 = "eb8eb19b841f2724116a282b6bb245fd08a22b9d7788576b06dbe477720274ef"


def constraint_names(table_name: str, constraint_type: type[object]) -> set[str]:
    table = Base.metadata.tables[table_name]
    return {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, constraint_type) and constraint.name is not None
    }


def index_by_name(table_name: str, name: str) -> Index:
    table = Base.metadata.tables[table_name]
    return next(index for index in table.indexes if index.name == name)


def test_0001_core_schema_is_frozen() -> None:
    migration = (MIGRATIONS / "0001_core_schema.py").read_text(encoding="utf-8")
    normalized = migration.replace("\r\n", "\n").encode()
    assert hashlib.sha256(normalized).hexdigest() == FROZEN_0001_SHA256


def test_0002_is_the_only_manual_execution_safety_revision() -> None:
    revision = MIGRATIONS / "0002_manual_execution_safety.py"
    assert revision.exists(), "manual execution safety requires a forward Alembic revision"
    migration = revision.read_text(encoding="utf-8")
    assert 'revision = "0002_manual_execution_safety"' in migration
    assert 'down_revision = "0001_core_schema"' in migration
    assert "CREATE TABLE manual_order_payload" in migration
    assert "CREATE TABLE order_reconciliation" in migration


def test_manual_execution_safety_tables_are_durable_model_contracts() -> None:
    assert {
        "telegram_update_receipt",
        "manual_preview",
        "manual_confirmation",
        "execution_control",
        "execution_incident",
        "order_reconciliation",
    } <= set(Base.metadata.tables)


def test_0004_persists_promotion_evidence_and_scheduler_desired_state() -> None:
    revision = MIGRATIONS / "0004_durable_promotion_authority.py"
    assert revision.exists()
    migration = revision.read_text(encoding="utf-8")
    assert 'revision = "0004_durable_promotion_authority"' in migration
    assert 'down_revision = "0003_target_replacement"' in migration
    expected = {
        "holdout_consumption",
        "promotion_security_state",
        "promotion_evidence_snapshot",
        "durable_promotion_decision",
        "live_activation_candidate",
        "live_activation_current",
        "live_activation_step_up_consumption",
        "control_step_up_consumption",
        "automation_activation",
        "automation_transition",
        "automation_lifecycle",
        "automation_desired_state",
    }
    assert expected <= set(Base.metadata.tables)
    for table_name in expected:
        assert f"CREATE TABLE {table_name}" in migration


def test_0005_binds_holdout_intervals_and_persists_trial_registry_snapshots() -> None:
    revision = MIGRATIONS / "0005_research_evidence_hardening.py"
    assert revision.exists()
    migration = revision.read_text(encoding="utf-8")
    assert 'revision = "0005_research_evidence_hardening"' in migration
    assert 'down_revision = "0004_durable_promotion_authority"' in migration
    assert "ADD COLUMN dataset_id VARCHAR(71) NOT NULL" in migration
    assert "UNIQUE (dataset_id, holdout_start, holdout_end)" in migration
    assert "BEFORE UPDATE OR DELETE ON holdout_consumption" in migration
    assert "CREATE TABLE trial_registry_snapshot" in migration
    assert "BEFORE UPDATE OR DELETE ON trial_registry_snapshot" in migration
    assert {
        "dataset_id",
        "holdout_start",
        "holdout_end",
    } <= set(Base.metadata.tables["holdout_consumption"].columns)
    assert "uq_holdout_consumption_dataset_interval" in constraint_names(
        "holdout_consumption",
        UniqueConstraint,
    )
    assert "trial_registry_snapshot" in Base.metadata.tables


def test_manual_confirmation_persists_hashes_and_references_only() -> None:
    table = Base.metadata.tables["manual_confirmation"]
    assert {"preview_id", "nonce_hash", "telegram_receipt_ref"} <= set(table.columns.keys())
    assert {"nonce", "raw_text", "telegram_user_id", "telegram_chat_id"}.isdisjoint(
        table.columns
    )
    assert "uq_manual_confirmation_preview_nonce" in constraint_names(
        "manual_confirmation",
        UniqueConstraint,
    )


def test_execution_control_and_reconciliation_have_single_account_and_order_owners() -> None:
    control = Base.metadata.tables["execution_control"]
    assert {
        "environment",
        "hashed_account",
        "execution_attestation_id",
        "live_state",
        "live_epoch",
        "risk_policy_epoch",
        "state",
        "incident_epoch",
        "version",
    } <= set(control.columns.keys())
    assert "uq_execution_control_account" in constraint_names(
        "execution_control",
        UniqueConstraint,
    )

    reconciliation = Base.metadata.tables["order_reconciliation"]
    assert reconciliation.primary_key.columns.keys() == ["exchange_order_id"]
    assert {
        "next_poll_at",
        "lease_owner",
        "lease_until",
        "fencing_token",
        "fill_stable_after",
        "last_snapshot_hash",
        "same_snapshot_count",
        "completed_at",
    } <= set(reconciliation.columns.keys())


def test_execution_rows_preserve_venue_quantity_and_authoritative_evidence() -> None:
    assert {
        "requested_venue_quantity",
        "venue_quantity_unit",
        "quanto_multiplier",
        "venue_state",
        "cumulative_venue_fill",
        "finish_as",
        "terminal_at",
        "last_reconciled_at",
    } <= set(Base.metadata.tables["exchange_order"].columns.keys())
    assert {
        "venue_state",
        "cumulative_venue_fill",
        "evidence_source",
        "result_hash",
    } <= set(Base.metadata.tables["exchange_order_update"].columns.keys())
    assert {
        "venue_quantity",
        "quantity_unit",
        "quote_quantity",
        "close_venue_quantity",
        "liquidity_role",
        "settle_currency",
        "point_fee_amount",
        "point_fee_currency",
        "gt_fee_amount",
        "gt_fee_currency",
        "rebate_amount",
        "rebate_currency",
    } <= set(Base.metadata.tables["fill"].columns.keys())
    assert {
        "quantity_unit",
        "next_exit_sequence",
        "active_stop_exchange_order_id",
        "pending_stop_exchange_order_id",
        "updated_at",
    } <= set(Base.metadata.tables["protection_generation"].columns.keys())
    assert {"quantity_unit", "reduce_only"} <= set(
        Base.metadata.tables["exit_attempt"].columns.keys()
    )
    for table_name, column_name in (
        ("exchange_order", "venue_quantity_unit"),
        ("fill", "quantity_unit"),
        ("protection_generation", "quantity_unit"),
        ("exit_attempt", "quantity_unit"),
    ):
        assert Base.metadata.tables[table_name].columns[column_name].nullable is False


def test_only_one_nonclosed_protection_generation_can_own_an_intent() -> None:
    active = index_by_name(
        "protection_generation",
        "uq_active_protection_generation",
    )
    assert active.unique is True
    predicate = str(active.dialect_options["postgresql"]["where"])
    assert "state NOT IN ('CLOSED', 'SUPERSEDED')" in predicate


def test_core_tables_cover_execution_provenance_audit_and_outbox() -> None:
    assert set(Base.metadata.tables) >= CORE_TABLE_NAMES
    assert {
        "dataset_snapshot",
        "strategy_version",
        "risk_policy_version",
        "scorecard",
        "promotion_decision",
        "order_intent",
        "order_leg",
        "protection_generation",
        "exit_attempt",
        "exchange_order",
        "exchange_order_update",
        "fill",
        "owned_quantity_ledger",
        "outbox_message",
        "manual_order_payload",
        "risk_reservation",
        "redacted_payload",
        "audit_event",
        "tombstone",
        "audit_anchor",
    } <= set(Base.metadata.tables)


def test_money_and_quantity_columns_are_numeric_never_float() -> None:
    numeric_columns = 0
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            assert not isinstance(column.type, Float)
            if isinstance(column.type, Numeric):
                numeric_columns += 1
                assert column.type.asdecimal is True
                assert column.type.precision == 38
                assert column.type.scale == 18

    assert numeric_columns >= 12


def test_unique_fill_update_outbox_and_client_mapping_constraints() -> None:
    assert "uq_fill_venue_identity" in constraint_names("fill", UniqueConstraint)
    assert "uq_exchange_order_update_version" in constraint_names(
        "exchange_order_update", UniqueConstraint
    )
    assert "uq_outbox_idempotency_key" in constraint_names("outbox_message", UniqueConstraint)
    assert "uq_exchange_order_client_text" in constraint_names("exchange_order", UniqueConstraint)
    assert "uq_exchange_order_logical_hash" in constraint_names("exchange_order", UniqueConstraint)
    assert "uq_owned_ledger_source" in constraint_names("owned_quantity_ledger", UniqueConstraint)


def test_gate_outbox_rows_bind_one_order_and_one_ordered_submission() -> None:
    table = Base.metadata.tables["outbox_message"]
    assert {
        "exchange_order_id",
        "submission_sequence",
        "request_started_at",
    } <= set(table.columns.keys())
    assert {
        foreign_key.target_fullname
        for foreign_key in table.columns.exchange_order_id.foreign_keys
    } == {"exchange_order.exchange_order_id"}

    order_binding = index_by_name("outbox_message", "uq_outbox_gate_exchange_order")
    sequence_binding = index_by_name(
        "outbox_message",
        "uq_outbox_gate_submission_sequence",
    )
    dispatch_order = index_by_name("outbox_message", "ix_outbox_intent_submission")
    assert order_binding.unique is True
    assert sequence_binding.unique is True
    assert dispatch_order.unique is False
    assert "kind = 'GATE_ORDER'" in str(
        order_binding.dialect_options["postgresql"]["where"]
    )
    assert "kind = 'GATE_ORDER'" in str(
        sequence_binding.dialect_options["postgresql"]["where"]
    )
    migration = (MIGRATIONS / "0002_manual_execution_safety.py").read_text(
        encoding="utf-8"
    )
    assert "exchange_order_id UUID" in migration
    assert "submission_sequence INTEGER DEFAULT 0 NOT NULL" in migration
    assert "request_started_at TIMESTAMP WITH TIME ZONE" in migration
    assert "CREATE UNIQUE INDEX uq_outbox_gate_exchange_order" in migration
    assert "CREATE UNIQUE INDEX uq_outbox_gate_submission_sequence" in migration


def test_partial_unique_indexes_enforce_active_owner_and_open_fenced_close() -> None:
    spot = index_by_name("order_intent", "uq_active_spot_owner")
    perpetual = index_by_name("order_intent", "uq_active_perpetual_owner")
    close = index_by_name("exit_attempt", "uq_open_fenced_close_per_intent")

    for index in (spot, perpetual, close):
        assert index.unique is True
        sql = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
        assert " WHERE " in sql

    assert "market_type = 'SPOT'" in str(spot.dialect_options["postgresql"]["where"])
    assert "market_type = 'PERPETUAL'" in str(perpetual.dialect_options["postgresql"]["where"])
    assert "state = 'OPEN'" in str(close.dialect_options["postgresql"]["where"])


def test_manual_payload_and_durable_risk_reservation_are_restart_safe() -> None:
    payload_columns = set(Base.metadata.tables["manual_order_payload"].columns.keys())
    assert {
        "payload_ref",
        "intent_id",
        "payload_hash",
        "canonical_payload",
        "created_at",
    } <= payload_columns

    reservation_columns = set(Base.metadata.tables["risk_reservation"].columns.keys())
    assert {
        "reservation_id",
        "intent_id",
        "preview_id",
        "environment",
        "hashed_account",
        "market_type",
        "owner_key",
        "planned_loss",
        "gap_stressed_loss",
        "spot_budget",
        "futures_margin",
        "futures_notional",
        "state",
        "created_at",
        "released_at",
    } <= reservation_columns

    active_owner = index_by_name("risk_reservation", "uq_active_risk_reservation_owner")
    assert active_owner.unique is True
    owner_predicate = str(active_owner.dialect_options["postgresql"]["where"])
    assert "state IN ('ACTIVE', 'SUBMITTED')" in owner_predicate

    migration = (MIGRATIONS / "0002_manual_execution_safety.py").read_text(
        encoding="utf-8"
    )
    assert "CREATE TABLE manual_order_payload" in migration
    assert "CREATE TABLE risk_reservation" in migration
    assert "WHERE state IN ('ACTIVE', 'SUBMITTED')" in migration


def test_intent_and_outbox_preserve_all_promotion_authority_epochs() -> None:
    required = {"execution_attestation_id", "live_epoch", "risk_policy_epoch"}
    assert required <= set(Base.metadata.tables["order_intent"].columns.keys())
    assert required <= set(Base.metadata.tables["outbox_message"].columns.keys())

    checks = constraint_names("order_intent", CheckConstraint)
    assert "ck_order_intent_automated_provenance" in checks
    assert "ck_order_intent_nonnegative_epochs" in checks
    assert "ck_outbox_message_nonnegative_epochs" in constraint_names(
        "outbox_message", CheckConstraint
    )


def test_audit_rows_hold_references_and_hashes_not_ttl_payload_text() -> None:
    audit_columns = set(Base.metadata.tables["audit_event"].columns.keys())
    assert {"redacted_payload_ref", "source_hash", "previous_hash", "event_hash"} <= audit_columns
    assert {"raw_text", "payload_body", "redacted_canonical_text"}.isdisjoint(audit_columns)
    assert {"expires_at", "tombstoned_at"} <= set(
        Base.metadata.tables["redacted_payload"].columns.keys()
    )
    assert "payload_ref" in Base.metadata.tables["tombstone"].columns
    assert {"audit_head", "tombstone_catalog_hash", "confirmed_at"} <= set(
        Base.metadata.tables["audit_anchor"].columns.keys()
    )


def test_all_persisted_times_are_timezone_aware_and_ddl_is_postgresql() -> None:
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, DateTime):
                assert column.type.timezone is True

    outbox_ddl = str(
        CreateTable(Base.metadata.tables["outbox_message"]).compile(dialect=postgresql.dialect())
    )
    assert "TIMESTAMP WITH TIME ZONE" in outbox_ddl
    assert "NUMERIC(38, 18)" in str(
        CreateTable(Base.metadata.tables["order_intent"]).compile(dialect=postgresql.dialect())
    )


def test_first_migration_is_versioned_and_alembic_uses_model_metadata() -> None:
    root = Path(__file__).parents[3]
    migration = (root / "alembic" / "versions" / "0001_core_schema.py").read_text(encoding="utf-8")
    env = (root / "alembic" / "env.py").read_text(encoding="utf-8")

    assert 'revision = "0001_core_schema"' in migration
    assert "def upgrade()" in migration
    assert "def downgrade()" in migration
    assert "target_metadata = Base.metadata" in env
