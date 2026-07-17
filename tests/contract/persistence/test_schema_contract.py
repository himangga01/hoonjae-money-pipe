"""Static PostgreSQL schema contract for durable trading authority."""

from pathlib import Path

from sqlalchemy import CheckConstraint, DateTime, Float, Index, Numeric, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from money_pipe.persistence.base import Base
from money_pipe.persistence.models import CORE_TABLE_NAMES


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
