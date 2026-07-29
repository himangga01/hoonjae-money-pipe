"""Persist authoritative promotion evidence and scheduler desired state."""

from alembic import op

revision = "0004_durable_promotion_authority"
down_revision = "0003_target_replacement"
branch_labels = None
depends_on = None

UPGRADE_SQL = (
    """
    CREATE TABLE holdout_consumption (
        evaluation_id VARCHAR(71) NOT NULL,
        holdout_start TIMESTAMP WITH TIME ZONE NOT NULL,
        holdout_end TIMESTAMP WITH TIME ZONE NOT NULL,
        candidate_hash VARCHAR(71) NOT NULL,
        risk_policy_hash VARCHAR(71) NOT NULL,
        completed_trades INTEGER NOT NULL,
        minimum_trades INTEGER NOT NULL,
        receipt_hash VARCHAR(71) NOT NULL,
        consumed_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_holdout_consumption PRIMARY KEY (evaluation_id),
        CONSTRAINT uq_holdout_consumption_receipt UNIQUE (receipt_hash),
        CONSTRAINT ck_holdout_consumption_positive_range
            CHECK (holdout_end > holdout_start),
        CONSTRAINT ck_holdout_consumption_trade_minimum
            CHECK (
                minimum_trades > 0 AND completed_trades >= minimum_trades
            )
    )
    """,
    """
    CREATE TABLE promotion_security_state (
        promotion_security_state_id UUID NOT NULL,
        environment VARCHAR(16) NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        state_json TEXT NOT NULL,
        live_state VARCHAR(16) NOT NULL,
        execution_attestation_id VARCHAR(71) NOT NULL,
        live_epoch BIGINT NOT NULL,
        risk_policy_epoch BIGINT NOT NULL,
        version BIGINT NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_promotion_security_state
            PRIMARY KEY (promotion_security_state_id),
        CONSTRAINT uq_promotion_security_state_account
            UNIQUE (environment, hashed_account),
        CONSTRAINT ck_promotion_security_state_environment
            CHECK (environment IN ('TESTNET', 'LIVE')),
        CONSTRAINT ck_promotion_security_state_live_state
            CHECK (
                live_state IN ('locked', 'candidate', 'unlocked', 'latched')
            ),
        CONSTRAINT ck_promotion_security_state_nonnegative_epochs
            CHECK (
                live_epoch >= 0 AND risk_policy_epoch >= 0 AND version >= 0
            )
    )
    """,
    """
    CREATE TABLE promotion_evidence_snapshot (
        evidence_hash VARCHAR(71) NOT NULL,
        evidence_type VARCHAR(32) NOT NULL,
        canonical_json TEXT NOT NULL,
        dataset_hash VARCHAR(71) NOT NULL,
        strategy_hash VARCHAR(71) NOT NULL,
        risk_policy_hash VARCHAR(71) NOT NULL,
        scorecard_hash VARCHAR(71) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_promotion_evidence_snapshot PRIMARY KEY (evidence_hash)
    )
    """,
    """
    CREATE TABLE durable_promotion_decision (
        decision_hash VARCHAR(71) NOT NULL,
        evidence_hash VARCHAR(71) NOT NULL,
        canonical_json TEXT NOT NULL,
        stage VARCHAR(32) NOT NULL,
        eligible BOOLEAN NOT NULL,
        execution_attestation_id VARCHAR(71),
        live_epoch BIGINT,
        risk_policy_epoch BIGINT,
        decided_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_durable_promotion_decision PRIMARY KEY (decision_hash),
        CONSTRAINT fk_durable_promotion_decision_evidence
            FOREIGN KEY (evidence_hash)
            REFERENCES promotion_evidence_snapshot (evidence_hash)
            ON DELETE RESTRICT,
        CONSTRAINT ck_durable_promotion_decision_epochs
            CHECK (
                (live_epoch IS NULL OR live_epoch >= 0)
                AND (risk_policy_epoch IS NULL OR risk_policy_epoch >= 0)
            )
    )
    """,
    """
    CREATE TABLE automation_activation (
        activation_hash VARCHAR(71) NOT NULL,
        artifact_hash VARCHAR(71) NOT NULL,
        artifact_json TEXT NOT NULL,
        environment VARCHAR(16) NOT NULL,
        promotion_decision_hash VARCHAR(71) NOT NULL,
        execution_attestation_id VARCHAR(71) NOT NULL,
        live_epoch BIGINT NOT NULL,
        risk_policy_epoch BIGINT NOT NULL,
        activated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        rollback BOOLEAN NOT NULL,
        CONSTRAINT pk_automation_activation PRIMARY KEY (activation_hash),
        CONSTRAINT fk_automation_activation_decision
            FOREIGN KEY (promotion_decision_hash)
            REFERENCES durable_promotion_decision (decision_hash)
            ON DELETE RESTRICT,
        CONSTRAINT ck_automation_activation_testnet_only
            CHECK (environment = 'TESTNET'),
        CONSTRAINT ck_automation_activation_nonnegative_epochs
            CHECK (live_epoch >= 0 AND risk_policy_epoch >= 0)
    )
    """,
    """
    CREATE TABLE automation_transition (
        transition_ref VARCHAR(71) NOT NULL,
        action VARCHAR(32) NOT NULL,
        activation_hash VARCHAR(71),
        environment VARCHAR(16) NOT NULL,
        state VARCHAR(16) NOT NULL,
        requested_at TIMESTAMP WITH TIME ZONE NOT NULL,
        applied_at TIMESTAMP WITH TIME ZONE,
        reason VARCHAR(64),
        CONSTRAINT pk_automation_transition PRIMARY KEY (transition_ref),
        CONSTRAINT fk_automation_transition_activation
            FOREIGN KEY (activation_hash)
            REFERENCES automation_activation (activation_hash)
            ON DELETE RESTRICT,
        CONSTRAINT ck_automation_transition_testnet_only
            CHECK (environment = 'TESTNET'),
        CONSTRAINT ck_automation_transition_state
            CHECK (state IN ('REQUESTED', 'APPLIED')),
        CONSTRAINT ck_automation_transition_application_state
            CHECK (
                (state = 'REQUESTED' AND applied_at IS NULL)
                OR (state = 'APPLIED' AND applied_at IS NOT NULL)
            )
    )
    """,
    """
    CREATE TABLE automation_lifecycle (
        lifecycle_ref VARCHAR(71) NOT NULL,
        transition_ref VARCHAR(71) NOT NULL,
        action VARCHAR(32) NOT NULL,
        activation_hash VARCHAR(71),
        environment VARCHAR(16) NOT NULL,
        recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
        reason VARCHAR(64),
        CONSTRAINT pk_automation_lifecycle PRIMARY KEY (lifecycle_ref),
        CONSTRAINT uq_automation_lifecycle_transition UNIQUE (transition_ref),
        CONSTRAINT fk_automation_lifecycle_transition
            FOREIGN KEY (transition_ref)
            REFERENCES automation_transition (transition_ref)
            ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE automation_desired_state (
        environment VARCHAR(16) NOT NULL,
        activation_hash VARCHAR(71),
        version BIGINT NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_automation_desired_state PRIMARY KEY (environment),
        CONSTRAINT fk_automation_desired_state_activation
            FOREIGN KEY (activation_hash)
            REFERENCES automation_activation (activation_hash)
            ON DELETE RESTRICT,
        CONSTRAINT ck_automation_desired_state_testnet_only
            CHECK (environment = 'TESTNET'),
        CONSTRAINT ck_automation_desired_state_nonnegative_version
            CHECK (version >= 0)
    )
    """,
)

DOWNGRADE_TABLES = (
    "automation_desired_state",
    "automation_lifecycle",
    "automation_transition",
    "automation_activation",
    "durable_promotion_decision",
    "promotion_evidence_snapshot",
    "promotion_security_state",
    "holdout_consumption",
)


def upgrade() -> None:
    """Add append-only evidence plus an idempotent desired-state projection."""
    for statement in UPGRADE_SQL:
        op.execute(statement)


def downgrade() -> None:
    """Remove only durable promotion authority tables in dependency order."""
    for table_name in DOWNGRADE_TABLES:
        op.drop_table(table_name)
