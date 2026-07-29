"""Bind holdout intervals globally and persist append-only trial registries."""

from alembic import op

revision = "0005_research_evidence_hardening"
down_revision = "0004_durable_promotion_authority"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Fail closed on legacy unbound receipts, then add durable research evidence."""
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM holdout_consumption LIMIT 1) THEN
                RAISE EXCEPTION
                    'holdout_dataset_binding_migration_requires_empty_table';
            END IF;
        END
        $$
        """
    )
    op.execute(
        """
        ALTER TABLE holdout_consumption
            ADD COLUMN dataset_id VARCHAR(71) NOT NULL,
            ADD CONSTRAINT uq_holdout_consumption_dataset_interval
                UNIQUE (dataset_id, holdout_start, holdout_end)
        """
    )
    op.execute(
        """
        CREATE FUNCTION reject_holdout_consumption_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'holdout_consumption_is_append_only';
        END
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_holdout_consumption_append_only
        BEFORE UPDATE OR DELETE ON holdout_consumption
        FOR EACH ROW
        EXECUTE FUNCTION reject_holdout_consumption_mutation()
        """
    )
    op.execute(
        """
        CREATE TABLE trial_registry_snapshot (
            sequence_hash VARCHAR(71) NOT NULL,
            registry_key VARCHAR(71) NOT NULL,
            previous_sequence_hash VARCHAR(71),
            event_count INTEGER NOT NULL,
            canonical_json TEXT NOT NULL,
            matrix_hash VARCHAR(71),
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            retained_until TIMESTAMP WITH TIME ZONE NOT NULL,
            CONSTRAINT pk_trial_registry_snapshot PRIMARY KEY (sequence_hash),
            CONSTRAINT uq_trial_registry_snapshot_sequence
                UNIQUE (registry_key, event_count),
            CONSTRAINT uq_trial_registry_snapshot_parent
                UNIQUE (registry_key, previous_sequence_hash),
            CONSTRAINT fk_trial_registry_snapshot_previous_sequence_hash_trial_registry_snapshot
                FOREIGN KEY (previous_sequence_hash)
                REFERENCES trial_registry_snapshot(sequence_hash)
                ON DELETE RESTRICT,
            CONSTRAINT ck_trial_registry_snapshot_positive_event_count
                CHECK (event_count > 0),
            CONSTRAINT ck_trial_registry_snapshot_positive_retention
                CHECK (retained_until > created_at)
        )
        """
    )
    op.execute(
        """
        CREATE FUNCTION reject_trial_registry_snapshot_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'trial_registry_snapshot_is_append_only';
        END
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_trial_registry_snapshot_append_only
        BEFORE UPDATE OR DELETE ON trial_registry_snapshot
        FOR EACH ROW
        EXECUTE FUNCTION reject_trial_registry_snapshot_mutation()
        """
    )


def downgrade() -> None:
    """Remove the research snapshot table and global holdout dataset binding."""
    op.drop_table("trial_registry_snapshot")
    op.execute("DROP FUNCTION reject_trial_registry_snapshot_mutation()")
    op.execute("DROP TRIGGER trg_holdout_consumption_append_only ON holdout_consumption")
    op.execute("DROP FUNCTION reject_holdout_consumption_mutation()")
    op.drop_constraint(
        "uq_holdout_consumption_dataset_interval",
        "holdout_consumption",
        type_="unique",
    )
    op.drop_column("holdout_consumption", "dataset_id")
