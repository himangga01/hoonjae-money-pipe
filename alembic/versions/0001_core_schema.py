"""Create the immutable core trading, provenance, audit, and outbox schema."""

from alembic import op

revision = "0001_core_schema"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE_SQL = (
    """
    CREATE TABLE audit_anchor (
        audit_anchor_id UUID NOT NULL,
        audit_head VARCHAR(71) NOT NULL,
        tombstone_catalog_hash VARCHAR(71) NOT NULL,
        worm_confirmation_ref VARCHAR(180) NOT NULL,
        confirmed_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_audit_anchor PRIMARY KEY (audit_anchor_id),
        CONSTRAINT uq_audit_anchor_heads UNIQUE (audit_head, tombstone_catalog_hash),
        CONSTRAINT uq_audit_anchor_worm_confirmation_ref UNIQUE (worm_confirmation_ref)
    )
    """,
    """
    CREATE TABLE dataset_snapshot (
        dataset_snapshot_id UUID NOT NULL,
        content_hash VARCHAR(71) NOT NULL,
        manifest_hash VARCHAR(71) NOT NULL,
        available_at TIMESTAMP WITH TIME ZONE NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_dataset_snapshot PRIMARY KEY (dataset_snapshot_id),
        CONSTRAINT uq_dataset_snapshot_content_hash UNIQUE (content_hash),
        CONSTRAINT uq_dataset_snapshot_manifest_hash UNIQUE (manifest_hash)
    )
    """,
    """
    CREATE TABLE redacted_payload (
        payload_id UUID NOT NULL,
        source_hash VARCHAR(71) NOT NULL,
        redacted_canonical_text TEXT NOT NULL,
        redaction_version VARCHAR(32) NOT NULL,
        received_at TIMESTAMP WITH TIME ZONE NOT NULL,
        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
        tombstoned_at TIMESTAMP WITH TIME ZONE,
        CONSTRAINT pk_redacted_payload PRIMARY KEY (payload_id),
        CONSTRAINT ck_redacted_payload_positive_ttl CHECK (expires_at > received_at)
    )
    """,
    """
    CREATE TABLE risk_policy_version (
        risk_policy_id UUID NOT NULL,
        content_hash VARCHAR(71) NOT NULL,
        environment VARCHAR(16) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_risk_policy_version PRIMARY KEY (risk_policy_id),
        CONSTRAINT ck_risk_policy_version_environment
            CHECK (environment IN ('TESTNET', 'LIVE')),
        CONSTRAINT uq_risk_policy_version_content_hash UNIQUE (content_hash)
    )
    """,
    """
    CREATE TABLE strategy_version (
        strategy_version_id UUID NOT NULL,
        content_hash VARCHAR(71) NOT NULL,
        artifact_hash VARCHAR(71) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_strategy_version PRIMARY KEY (strategy_version_id),
        CONSTRAINT uq_strategy_version_content_hash UNIQUE (content_hash),
        CONSTRAINT uq_strategy_version_artifact_hash UNIQUE (artifact_hash)
    )
    """,
    """
    CREATE TABLE tombstone (
        tombstone_id UUID NOT NULL,
        sequence BIGINT NOT NULL,
        previous_hash VARCHAR(71) NOT NULL,
        tombstone_hash VARCHAR(71) NOT NULL,
        payload_ref UUID NOT NULL,
        payload_hash VARCHAR(71) NOT NULL,
        deletion_reason VARCHAR(64) NOT NULL,
        deleted_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_tombstone PRIMARY KEY (tombstone_id),
        CONSTRAINT uq_tombstone_payload_ref UNIQUE (payload_ref),
        CONSTRAINT uq_tombstone_sequence UNIQUE (sequence),
        CONSTRAINT uq_tombstone_tombstone_hash UNIQUE (tombstone_hash)
    )
    """,
    """
    CREATE TABLE audit_event (
        audit_event_id UUID NOT NULL,
        sequence BIGINT NOT NULL,
        previous_hash VARCHAR(71) NOT NULL,
        event_hash VARCHAR(71) NOT NULL,
        event_type VARCHAR(64) NOT NULL,
        entity_ref VARCHAR(180) NOT NULL,
        redacted_payload_ref UUID,
        source_hash VARCHAR(71),
        causal_parent_refs VARCHAR(71)[] NOT NULL,
        evidence_refs VARCHAR(71)[] NOT NULL,
        occurred_at TIMESTAMP WITH TIME ZONE NOT NULL,
        recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_audit_event PRIMARY KEY (audit_event_id),
        CONSTRAINT uq_audit_event_sequence UNIQUE (sequence),
        CONSTRAINT uq_audit_event_event_hash UNIQUE (event_hash),
        CONSTRAINT fk_audit_event_redacted_payload_ref_redacted_payload
            FOREIGN KEY (redacted_payload_ref)
            REFERENCES redacted_payload (payload_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE order_intent (
        intent_id UUID NOT NULL,
        correlation_id UUID NOT NULL,
        source_type VARCHAR(16) NOT NULL,
        environment VARCHAR(16) NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        market_type VARCHAR(16) NOT NULL,
        symbol VARCHAR(64) NOT NULL,
        base_asset VARCHAR(32),
        direction VARCHAR(16) NOT NULL,
        state VARCHAR(32) NOT NULL,
        budget_usdt NUMERIC(38, 18) NOT NULL,
        planned_loss NUMERIC(38, 18) NOT NULL,
        strategy_version_id UUID,
        dataset_snapshot_id UUID,
        risk_policy_id UUID NOT NULL,
        execution_attestation_id VARCHAR(71) NOT NULL,
        live_epoch BIGINT NOT NULL,
        risk_policy_epoch BIGINT NOT NULL,
        version BIGINT NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_order_intent PRIMARY KEY (intent_id),
        CONSTRAINT ck_order_intent_source_type
            CHECK (source_type IN ('MANUAL', 'AUTOMATED')),
        CONSTRAINT ck_order_intent_environment
            CHECK (environment IN ('TESTNET', 'LIVE')),
        CONSTRAINT ck_order_intent_market_type
            CHECK (market_type IN ('SPOT', 'PERPETUAL')),
        CONSTRAINT ck_order_intent_direction CHECK (direction IN ('LONG', 'SHORT')),
        CONSTRAINT ck_order_intent_automated_provenance
            CHECK (
                source_type <> 'AUTOMATED'
                OR (strategy_version_id IS NOT NULL AND dataset_snapshot_id IS NOT NULL)
            ),
        CONSTRAINT ck_order_intent_spot_base_asset
            CHECK (market_type <> 'SPOT' OR base_asset IS NOT NULL),
        CONSTRAINT ck_order_intent_nonnegative_epochs
            CHECK (live_epoch >= 0 AND risk_policy_epoch >= 0 AND version >= 0),
        CONSTRAINT ck_order_intent_nonnegative_amounts
            CHECK (budget_usdt >= 0 AND planned_loss >= 0),
        CONSTRAINT uq_order_intent_correlation_id UNIQUE (correlation_id),
        CONSTRAINT fk_order_intent_strategy_version_id_strategy_version
            FOREIGN KEY (strategy_version_id)
            REFERENCES strategy_version (strategy_version_id) ON DELETE RESTRICT,
        CONSTRAINT fk_order_intent_dataset_snapshot_id_dataset_snapshot
            FOREIGN KEY (dataset_snapshot_id)
            REFERENCES dataset_snapshot (dataset_snapshot_id) ON DELETE RESTRICT,
        CONSTRAINT fk_order_intent_risk_policy_id_risk_policy_version
            FOREIGN KEY (risk_policy_id)
            REFERENCES risk_policy_version (risk_policy_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE scorecard (
        scorecard_id UUID NOT NULL,
        dataset_snapshot_id UUID NOT NULL,
        strategy_version_id UUID NOT NULL,
        risk_policy_id UUID NOT NULL,
        formula_version VARCHAR(32) NOT NULL,
        content_hash VARCHAR(71) NOT NULL,
        score NUMERIC(38, 18) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_scorecard PRIMARY KEY (scorecard_id),
        CONSTRAINT fk_scorecard_dataset_snapshot_id_dataset_snapshot
            FOREIGN KEY (dataset_snapshot_id)
            REFERENCES dataset_snapshot (dataset_snapshot_id) ON DELETE RESTRICT,
        CONSTRAINT fk_scorecard_strategy_version_id_strategy_version
            FOREIGN KEY (strategy_version_id)
            REFERENCES strategy_version (strategy_version_id) ON DELETE RESTRICT,
        CONSTRAINT fk_scorecard_risk_policy_id_risk_policy_version
            FOREIGN KEY (risk_policy_id)
            REFERENCES risk_policy_version (risk_policy_id) ON DELETE RESTRICT,
        CONSTRAINT uq_scorecard_content_hash UNIQUE (content_hash)
    )
    """,
    """
    CREATE TABLE exit_attempt (
        exit_attempt_id UUID NOT NULL,
        intent_id UUID NOT NULL,
        protection_generation BIGINT NOT NULL,
        sequence BIGINT NOT NULL,
        state VARCHAR(24) NOT NULL,
        authoritative_owned_quantity NUMERIC(38, 18) NOT NULL,
        requested_quantity NUMERIC(38, 18) NOT NULL,
        request_fingerprint VARCHAR(71) NOT NULL,
        CONSTRAINT pk_exit_attempt PRIMARY KEY (exit_attempt_id),
        CONSTRAINT uq_exit_attempt_sequence
            UNIQUE (intent_id, protection_generation, sequence),
        CONSTRAINT ck_exit_attempt_nonnegative_values
            CHECK (
                protection_generation >= 0 AND sequence >= 0
                AND authoritative_owned_quantity >= 0 AND requested_quantity >= 0
            ),
        CONSTRAINT fk_exit_attempt_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE order_leg (
        leg_id UUID NOT NULL,
        intent_id UUID NOT NULL,
        leg_type VARCHAR(32) NOT NULL,
        leg_index INTEGER NOT NULL,
        requested_quantity NUMERIC(38, 18) NOT NULL,
        filled_quantity NUMERIC(38, 18) NOT NULL,
        exited_quantity NUMERIC(38, 18) NOT NULL,
        owned_quantity NUMERIC(38, 18) NOT NULL,
        state VARCHAR(32) NOT NULL,
        CONSTRAINT pk_order_leg PRIMARY KEY (leg_id),
        CONSTRAINT uq_order_leg_identity UNIQUE (intent_id, leg_type, leg_index),
        CONSTRAINT ck_order_leg_nonnegative_values
            CHECK (
                leg_index >= 0 AND requested_quantity >= 0 AND filled_quantity >= 0
                AND exited_quantity >= 0 AND owned_quantity >= 0
            ),
        CONSTRAINT fk_order_leg_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE outbox_message (
        outbox_id UUID NOT NULL,
        intent_id UUID NOT NULL,
        idempotency_key VARCHAR(200) NOT NULL,
        kind VARCHAR(32) NOT NULL,
        payload_ref VARCHAR(180) NOT NULL,
        exposure_increasing BOOLEAN NOT NULL,
        execution_attestation_id VARCHAR(71) NOT NULL,
        live_epoch BIGINT NOT NULL,
        risk_policy_epoch BIGINT NOT NULL,
        state VARCHAR(32) NOT NULL,
        claim_owner VARCHAR(200),
        fencing_token BIGINT DEFAULT 0 NOT NULL,
        claim_until TIMESTAMP WITH TIME ZONE,
        attempt INTEGER DEFAULT 0 NOT NULL,
        next_retry_at TIMESTAMP WITH TIME ZONE NOT NULL,
        fixed_request_expiry TIMESTAMP WITH TIME ZONE,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        acked_at TIMESTAMP WITH TIME ZONE,
        external_reference VARCHAR(180),
        poison_reason VARCHAR(64),
        CONSTRAINT pk_outbox_message PRIMARY KEY (outbox_id),
        CONSTRAINT uq_outbox_idempotency_key UNIQUE (idempotency_key),
        CONSTRAINT ck_outbox_message_state
            CHECK (state IN ('PENDING', 'CLAIMED', 'UNKNOWN_IN_FLIGHT', 'ACKED', 'POISON')),
        CONSTRAINT ck_outbox_message_nonnegative_epochs
            CHECK (
                live_epoch >= 0 AND risk_policy_epoch >= 0
                AND fencing_token >= 0 AND attempt >= 0
            ),
        CONSTRAINT fk_outbox_message_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE owned_quantity_ledger (
        ledger_entry_id UUID NOT NULL,
        intent_id UUID NOT NULL,
        source_kind VARCHAR(32) NOT NULL,
        source_id VARCHAR(128) NOT NULL,
        signed_quantity NUMERIC(38, 18) NOT NULL,
        currency VARCHAR(32) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_owned_quantity_ledger PRIMARY KEY (ledger_entry_id),
        CONSTRAINT uq_owned_ledger_source UNIQUE (intent_id, source_kind, source_id),
        CONSTRAINT ck_owned_quantity_ledger_nonzero_quantity CHECK (signed_quantity <> 0),
        CONSTRAINT fk_owned_quantity_ledger_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE promotion_decision (
        promotion_decision_id UUID NOT NULL,
        scorecard_id UUID NOT NULL,
        decision_type VARCHAR(32) NOT NULL,
        evidence_hash VARCHAR(71) NOT NULL,
        execution_attestation_id VARCHAR(71) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_promotion_decision PRIMARY KEY (promotion_decision_id),
        CONSTRAINT fk_promotion_decision_scorecard_id_scorecard
            FOREIGN KEY (scorecard_id) REFERENCES scorecard (scorecard_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE protection_generation (
        protection_generation_id UUID NOT NULL,
        intent_id UUID NOT NULL,
        generation BIGINT NOT NULL,
        owner_kind VARCHAR(32) NOT NULL,
        state VARCHAR(32) NOT NULL,
        lease_owner VARCHAR(128),
        fencing_token BIGINT NOT NULL,
        lease_until TIMESTAMP WITH TIME ZONE,
        protected_quantity NUMERIC(38, 18) NOT NULL,
        stop_trigger NUMERIC(38, 18) NOT NULL,
        CONSTRAINT pk_protection_generation PRIMARY KEY (protection_generation_id),
        CONSTRAINT uq_protection_generation UNIQUE (intent_id, generation),
        CONSTRAINT ck_protection_generation_nonnegative_values
            CHECK (
                generation >= 0 AND fencing_token >= 0
                AND protected_quantity >= 0 AND stop_trigger > 0
            ),
        CONSTRAINT fk_protection_generation_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE exchange_order (
        exchange_order_id UUID NOT NULL,
        intent_id UUID NOT NULL,
        leg_id UUID,
        exit_attempt_id UUID,
        client_text VARCHAR(30) NOT NULL,
        logical_submission_hash VARCHAR(71) NOT NULL,
        logical_submission_bytes BYTEA NOT NULL,
        gate_order_id VARCHAR(128),
        side VARCHAR(8) NOT NULL,
        action VARCHAR(16) NOT NULL,
        price NUMERIC(38, 18),
        quantity NUMERIC(38, 18) NOT NULL,
        state VARCHAR(32) NOT NULL,
        version BIGINT NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_exchange_order PRIMARY KEY (exchange_order_id),
        CONSTRAINT uq_exchange_order_client_text UNIQUE (client_text),
        CONSTRAINT uq_exchange_order_logical_hash UNIQUE (logical_submission_hash),
        CONSTRAINT ck_exchange_order_positive_quantity_version
            CHECK (quantity > 0 AND version >= 0),
        CONSTRAINT fk_exchange_order_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT,
        CONSTRAINT fk_exchange_order_leg_id_order_leg
            FOREIGN KEY (leg_id) REFERENCES order_leg (leg_id) ON DELETE RESTRICT,
        CONSTRAINT fk_exchange_order_exit_attempt_id_exit_attempt
            FOREIGN KEY (exit_attempt_id)
            REFERENCES exit_attempt (exit_attempt_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE exchange_order_update (
        order_update_id UUID NOT NULL,
        exchange_order_id UUID NOT NULL,
        exchange_update_id VARCHAR(128) NOT NULL,
        exchange_version BIGINT NOT NULL,
        state VARCHAR(32) NOT NULL,
        cumulative_fill NUMERIC(38, 18) NOT NULL,
        event_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_exchange_order_update PRIMARY KEY (order_update_id),
        CONSTRAINT uq_exchange_order_update_version
            UNIQUE (exchange_order_id, exchange_update_id, exchange_version),
        CONSTRAINT ck_exchange_order_update_nonnegative_values
            CHECK (exchange_version >= 0 AND cumulative_fill >= 0),
        CONSTRAINT fk_exchange_order_update_exchange_order_id_exchange_order
            FOREIGN KEY (exchange_order_id)
            REFERENCES exchange_order (exchange_order_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE fill (
        fill_id UUID NOT NULL,
        environment VARCHAR(16) NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        gate_trade_id VARCHAR(128) NOT NULL,
        exchange_order_id UUID NOT NULL,
        intent_id UUID NOT NULL,
        price NUMERIC(38, 18) NOT NULL,
        quantity NUMERIC(38, 18) NOT NULL,
        fee_amount NUMERIC(38, 18) NOT NULL,
        fee_currency VARCHAR(32) NOT NULL,
        event_at TIMESTAMP WITH TIME ZONE NOT NULL,
        received_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_fill PRIMARY KEY (fill_id),
        CONSTRAINT uq_fill_venue_identity UNIQUE (environment, hashed_account, gate_trade_id),
        CONSTRAINT ck_fill_positive_price_quantity CHECK (price > 0 AND quantity > 0),
        CONSTRAINT fk_fill_exchange_order_id_exchange_order
            FOREIGN KEY (exchange_order_id)
            REFERENCES exchange_order (exchange_order_id) ON DELETE RESTRICT,
        CONSTRAINT fk_fill_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE UNIQUE INDEX uq_active_perpetual_owner
    ON order_intent (environment, hashed_account, symbol)
    WHERE market_type = 'PERPETUAL'
      AND state IN (
        'PERSISTED', 'SUBMITTING', 'WORKING', 'PARTIALLY_FILLED',
        'CANCELLING', 'EXITING', 'PAUSED', 'LATCHED_CRITICAL'
      )
    """,
    """
    CREATE UNIQUE INDEX uq_active_spot_owner
    ON order_intent (environment, hashed_account, base_asset)
    WHERE market_type = 'SPOT'
      AND state IN (
        'PERSISTED', 'SUBMITTING', 'WORKING', 'PARTIALLY_FILLED',
        'CANCELLING', 'EXITING', 'PAUSED', 'LATCHED_CRITICAL'
      )
    """,
    """
    CREATE UNIQUE INDEX uq_open_fenced_close_per_intent
    ON exit_attempt (intent_id) WHERE state = 'OPEN'
    """,
    """
    CREATE INDEX ix_outbox_dispatchable
    ON outbox_message (state, next_retry_at)
    """,
)

DOWNGRADE_TABLES = (
    "fill",
    "exchange_order_update",
    "exchange_order",
    "protection_generation",
    "promotion_decision",
    "owned_quantity_ledger",
    "outbox_message",
    "order_leg",
    "exit_attempt",
    "scorecard",
    "order_intent",
    "audit_event",
    "tombstone",
    "strategy_version",
    "risk_policy_version",
    "redacted_payload",
    "dataset_snapshot",
    "audit_anchor",
)


def upgrade() -> None:
    """Apply the frozen PostgreSQL DDL snapshot in dependency order."""
    for statement in UPGRADE_SQL:
        op.execute(statement)


def downgrade() -> None:
    """Drop the first revision in reverse dependency order."""
    for table_name in DOWNGRADE_TABLES:
        op.drop_table(table_name)
