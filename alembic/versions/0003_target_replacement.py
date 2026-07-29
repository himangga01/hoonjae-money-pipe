"""Add a durable perpetual target replacement lane."""

from alembic import op

revision = "0003_target_replacement"
down_revision = "0002_manual_execution_safety"
branch_labels = None
depends_on = None

UPGRADE_SQL = (
    """
    ALTER TABLE order_leg
        ADD COLUMN target_revision BIGINT
    """,
    """
    UPDATE order_leg
    SET target_revision = 1
    WHERE leg_type = 'TARGET'
    """,
    """
    ALTER TABLE order_leg
        ADD CONSTRAINT ck_order_leg_target_revision
            CHECK (
                (
                    leg_type = 'TARGET'
                    AND target_revision IS NOT NULL
                    AND target_revision > 0
                )
                OR (
                    leg_type <> 'TARGET'
                    AND target_revision IS NULL
                )
            )
    """,
    """
    ALTER TABLE protection_generation
        ADD COLUMN target_revision BIGINT DEFAULT 0 NOT NULL,
        ADD COLUMN target_state VARCHAR(24) DEFAULT 'NONE' NOT NULL,
        ADD COLUMN target_sized_quantity NUMERIC(38, 18) DEFAULT 0 NOT NULL
    """,
    """
    UPDATE protection_generation AS protection
    SET
        target_revision = CASE
            WHEN target_totals.target_count > 0 THEN 1
            ELSE 0
        END,
        target_state = CASE
            WHEN target_totals.target_count > 0 THEN 'DRAINING'
            WHEN intent.market_type = 'SPOT' THEN 'CLOSED'
            ELSE 'NONE'
        END,
        target_sized_quantity = target_totals.target_quantity
    FROM (
        SELECT
            intent.intent_id,
            COUNT(leg.leg_id) AS target_count,
            COALESCE(SUM(leg.requested_quantity), 0) AS target_quantity
        FROM order_intent AS intent
        LEFT JOIN order_leg AS leg
            ON leg.intent_id = intent.intent_id
            AND leg.leg_type = 'TARGET'
        GROUP BY intent.intent_id
    ) AS target_totals
    JOIN order_intent AS intent
        ON intent.intent_id = target_totals.intent_id
    WHERE target_totals.intent_id = protection.intent_id
    """,
    """
    ALTER TABLE protection_generation
        ADD CONSTRAINT ck_protection_generation_target_revision_state
            CHECK (
                target_revision >= 0
                AND target_state IN (
                    'NONE', 'CREATING', 'ACTIVE', 'DRAINING', 'CLOSED'
                )
            ),
        ADD CONSTRAINT ck_protection_generation_target_sized_quantity
            CHECK (target_sized_quantity >= 0)
    """,
)

DOWNGRADE_SQL = (
    """
    ALTER TABLE protection_generation
        DROP CONSTRAINT ck_protection_generation_target_sized_quantity,
        DROP CONSTRAINT ck_protection_generation_target_revision_state,
        DROP COLUMN target_sized_quantity,
        DROP COLUMN target_state,
        DROP COLUMN target_revision
    """,
    """
    ALTER TABLE order_leg
        DROP CONSTRAINT ck_order_leg_target_revision,
        DROP COLUMN target_revision
    """,
)


def upgrade() -> None:
    """Add target replacement state without changing stop ownership."""
    for statement in UPGRADE_SQL:
        op.execute(statement)


def downgrade() -> None:
    """Remove only the target replacement lane."""
    for statement in DOWNGRADE_SQL:
        op.execute(statement)
