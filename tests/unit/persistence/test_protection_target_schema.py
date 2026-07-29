"""Schema contract for the durable perpetual target replacement lane."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

from sqlalchemy import CheckConstraint

from money_pipe.persistence.base import Base
from money_pipe.persistence import models as _models  # noqa: F401

MIGRATION = (
    Path(__file__).parents[3]
    / "alembic"
    / "versions"
    / "0003_target_replacement.py"
)


def _check_names(table_name: str) -> set[str]:
    return {
        constraint.name
        for constraint in Base.metadata.tables[table_name].constraints
        if isinstance(constraint, CheckConstraint) and constraint.name is not None
    }


def _load_migration() -> ModuleType:
    spec = spec_from_file_location("target_replacement_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_target_revision_lane_is_durable_and_separate_from_stop_state() -> None:
    protection = Base.metadata.tables["protection_generation"]
    target_revision = protection.c.target_revision
    target_state = protection.c.target_state
    target_sized_quantity = protection.c.target_sized_quantity

    assert not target_revision.nullable
    assert not target_state.nullable
    assert not target_sized_quantity.nullable
    assert {
        "ck_protection_generation_target_revision_state",
        "ck_protection_generation_target_sized_quantity",
    } <= _check_names("protection_generation")
    assert {
        "state",
        "active_stop_exchange_order_id",
        "pending_stop_exchange_order_id",
    } <= set(protection.columns.keys())


def test_only_target_legs_require_a_positive_target_revision() -> None:
    leg = Base.metadata.tables["order_leg"]

    assert leg.c.target_revision.nullable
    assert "ck_order_leg_target_revision" in _check_names("order_leg")


def test_0003_migrates_target_lane_forward_and_back() -> None:
    migration = _load_migration()

    assert migration.revision == "0003_target_replacement"
    assert migration.down_revision == "0002_manual_execution_safety"
    upgrade_sql = "\n".join(migration.UPGRADE_SQL)
    downgrade_sql = "\n".join(migration.DOWNGRADE_SQL)
    assert "ADD COLUMN target_revision" in upgrade_sql
    assert "ADD COLUMN target_state" in upgrade_sql
    assert "ADD COLUMN target_sized_quantity" in upgrade_sql
    assert "intent.market_type = 'SPOT'" in upgrade_sql
    assert "WHEN target_totals.target_count > 0 THEN 'DRAINING'" in upgrade_sql
    assert "WHEN target_totals.target_count > 0 THEN 'ACTIVE'" not in upgrade_sql
    assert "THEN 'DRAINING'" in upgrade_sql
    assert "DROP COLUMN target_revision" in downgrade_sql
    assert "DROP COLUMN target_state" in downgrade_sql
    assert "DROP COLUMN target_sized_quantity" in downgrade_sql
