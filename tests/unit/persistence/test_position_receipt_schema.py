"""Static schema contract for the authoritative Gate position receipt lane."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from sqlalchemy import CheckConstraint, UniqueConstraint

from money_pipe.persistence.base import Base

MIGRATION = (
    Path(__file__).parents[3]
    / "alembic"
    / "versions"
    / "0006_perpetual_target_position_receipt.py"
)


def _constraint_names(kind: type[object]) -> set[str]:
    table = Base.metadata.tables["gate_position_receipt_application"]
    return {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, kind) and constraint.name is not None
    }


def test_position_receipt_model_persists_last_applied_intent_snapshot() -> None:
    table = Base.metadata.tables["gate_position_receipt_application"]

    assert {
        "intent_id",
        "environment",
        "hashed_account",
        "market_type",
        "symbol",
        "side",
        "venue_position_quantity",
        "quantity_unit",
        "observed_at",
        "source_hash",
        "source_sequence",
        "receipt_hash",
        "applied_target_revision",
        "applied_at",
    } == set(table.columns)
    assert "uq_gate_position_receipt_hash" in _constraint_names(UniqueConstraint)
    assert {
        "ck_gate_position_receipt_application_environment",
        "ck_gate_position_receipt_application_perpetual_contract",
        "ck_gate_position_receipt_application_side",
        "ck_gate_position_receipt_application_nonnegative_values",
    } <= _constraint_names(CheckConstraint)


def test_0006_creates_position_receipt_application_after_0005() -> None:
    spec = spec_from_file_location("position_receipt_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    text = MIGRATION.read_text(encoding="utf-8")

    assert migration.revision == "0006_perpetual_target_position_receipt"
    assert migration.down_revision == "0005_research_evidence_hardening"
    assert "CREATE TABLE gate_position_receipt_application" in text
    assert "DROP TABLE gate_position_receipt_application" in text
