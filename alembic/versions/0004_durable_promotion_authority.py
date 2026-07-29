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
    CREATE TABLE live_activation_candidate (
        activation_hash VARCHAR(71) NOT NULL,
        environment VARCHAR(16) NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        candidate_json TEXT NOT NULL,
        kind VARCHAR(16) NOT NULL,
        promotion_decision_hash VARCHAR(71) NOT NULL,
        authorization_challenge_hash VARCHAR(71) NOT NULL,
        prior_candidate_hash VARCHAR(71),
        live_epoch BIGINT NOT NULL,
        risk_policy_epoch BIGINT NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_live_activation_candidate PRIMARY KEY (activation_hash),
        CONSTRAINT uq_live_activation_candidate_step_up
            UNIQUE (authorization_challenge_hash),
        CONSTRAINT uq_live_activation_candidate_account
            UNIQUE (environment, hashed_account, activation_hash),
        CONSTRAINT uq_live_activation_candidate_consumption_binding
            UNIQUE (
                environment,
                hashed_account,
                authorization_challenge_hash,
                activation_hash
            ),
        CONSTRAINT fk_live_activation_candidate_decision
            FOREIGN KEY (promotion_decision_hash)
            REFERENCES durable_promotion_decision (decision_hash)
            ON DELETE RESTRICT,
        CONSTRAINT fk_live_activation_candidate_prior_account
            FOREIGN KEY (
                environment,
                hashed_account,
                prior_candidate_hash
            )
            REFERENCES live_activation_candidate (
                environment,
                hashed_account,
                activation_hash
            )
            ON DELETE RESTRICT,
        CONSTRAINT ck_live_activation_candidate_live_only
            CHECK (environment = 'LIVE'),
        CONSTRAINT ck_live_activation_candidate_activation_kind
            CHECK (kind IN ('AUTOMATED', 'MANUAL')),
        CONSTRAINT ck_live_activation_candidate_nonnegative_epochs
            CHECK (live_epoch >= 0 AND risk_policy_epoch >= 0)
    )
    """,
    """
    CREATE TABLE live_activation_current (
        live_activation_current_id UUID NOT NULL,
        environment VARCHAR(16) NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        activation_hash VARCHAR(71) NOT NULL,
        version BIGINT NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_live_activation_current
            PRIMARY KEY (live_activation_current_id),
        CONSTRAINT uq_live_activation_current_account
            UNIQUE (environment, hashed_account),
        CONSTRAINT uq_live_activation_current_activation
            UNIQUE (activation_hash),
        CONSTRAINT fk_live_activation_current_candidate_account
            FOREIGN KEY (environment, hashed_account, activation_hash)
            REFERENCES live_activation_candidate (
                environment,
                hashed_account,
                activation_hash
            )
            ON DELETE RESTRICT,
        CONSTRAINT ck_live_activation_current_live_only
            CHECK (environment = 'LIVE'),
        CONSTRAINT ck_live_activation_current_nonnegative_version
            CHECK (version >= 0)
    )
    """,
    """
    CREATE TABLE live_activation_step_up_consumption (
        authorization_challenge_hash VARCHAR(71) NOT NULL,
        activation_hash VARCHAR(71) NOT NULL,
        environment VARCHAR(16) NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        consumed_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_live_activation_step_up_consumption
            PRIMARY KEY (authorization_challenge_hash),
        CONSTRAINT uq_live_activation_step_up_candidate
            UNIQUE (activation_hash),
        CONSTRAINT fk_live_activation_step_up_candidate_binding
            FOREIGN KEY (
                environment,
                hashed_account,
                authorization_challenge_hash,
                activation_hash
            )
            REFERENCES live_activation_candidate (
                environment,
                hashed_account,
                authorization_challenge_hash,
                activation_hash
            )
            ON DELETE RESTRICT,
        CONSTRAINT ck_live_activation_step_up_live_only
            CHECK (environment = 'LIVE')
    )
    """,
    """
    CREATE TABLE control_step_up_consumption (
        challenge_ref VARCHAR(71) NOT NULL,
        callback_ref_hash VARCHAR(71) NOT NULL,
        promotion_security_state_id UUID NOT NULL,
        execution_control_id UUID NOT NULL,
        operation VARCHAR(32) NOT NULL,
        incident_epoch BIGINT NOT NULL,
        audit_head VARCHAR(71) NOT NULL,
        event_watermark VARCHAR(71) NOT NULL,
        context_hash VARCHAR(71) NOT NULL,
        verified_at TIMESTAMP WITH TIME ZONE NOT NULL,
        consumed_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_control_step_up_consumption PRIMARY KEY (challenge_ref),
        CONSTRAINT uq_control_step_up_consumption_callback
            UNIQUE (callback_ref_hash),
        CONSTRAINT fk_control_step_up_consumption_state
            FOREIGN KEY (promotion_security_state_id)
            REFERENCES promotion_security_state (promotion_security_state_id)
            ON DELETE RESTRICT,
        CONSTRAINT fk_control_step_up_consumption_control
            FOREIGN KEY (execution_control_id)
            REFERENCES execution_control (execution_control_id)
            ON DELETE RESTRICT,
        CONSTRAINT ck_control_step_up_consumption_operation
            CHECK (
                operation IN (
                    'RESUME',
                    'EMERGENCY_FLATTEN',
                    'LIVE_UNLOCK'
                )
            ),
        CONSTRAINT ck_control_step_up_consumption_incident_epoch
            CHECK (incident_epoch >= 0)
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
    "control_step_up_consumption",
    "live_activation_current",
    "live_activation_step_up_consumption",
    "live_activation_candidate",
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
