"""Add restart-safe manual execution, reconciliation, and control state."""

from alembic import op

revision = "0002_manual_execution_safety"
down_revision = "0001_core_schema"
branch_labels = None
depends_on = None

UPGRADE_SQL = (
    """
    CREATE TABLE manual_order_payload (
        payload_ref VARCHAR(180) NOT NULL,
        intent_id UUID NOT NULL,
        payload_hash VARCHAR(71) NOT NULL,
        canonical_payload BYTEA NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_manual_order_payload PRIMARY KEY (payload_ref),
        CONSTRAINT uq_manual_order_payload_intent_id UNIQUE (intent_id),
        CONSTRAINT uq_manual_order_payload_payload_hash UNIQUE (payload_hash),
        CONSTRAINT fk_manual_order_payload_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE risk_reservation (
        reservation_id UUID NOT NULL,
        intent_id UUID NOT NULL,
        preview_id UUID NOT NULL,
        environment VARCHAR(16) NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        market_type VARCHAR(16) NOT NULL,
        owner_key VARCHAR(64) NOT NULL,
        planned_loss NUMERIC(38, 18) NOT NULL,
        gap_stressed_loss NUMERIC(38, 18) NOT NULL,
        spot_budget NUMERIC(38, 18) NOT NULL,
        futures_margin NUMERIC(38, 18) NOT NULL,
        futures_notional NUMERIC(38, 18) NOT NULL,
        leverage NUMERIC(38, 18) NOT NULL,
        state VARCHAR(16) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        released_at TIMESTAMP WITH TIME ZONE,
        CONSTRAINT pk_risk_reservation PRIMARY KEY (reservation_id),
        CONSTRAINT uq_risk_reservation_intent_id UNIQUE (intent_id),
        CONSTRAINT uq_risk_reservation_preview_id UNIQUE (preview_id),
        CONSTRAINT ck_risk_reservation_environment
            CHECK (environment IN ('TESTNET', 'LIVE')),
        CONSTRAINT ck_risk_reservation_market_type
            CHECK (market_type IN ('SPOT', 'PERPETUAL')),
        CONSTRAINT ck_risk_reservation_state
            CHECK (state IN ('ACTIVE', 'SUBMITTED', 'RELEASED')),
        CONSTRAINT ck_risk_reservation_nonnegative_exposure
            CHECK (
                planned_loss >= 0 AND gap_stressed_loss >= 0 AND spot_budget >= 0
                AND futures_margin >= 0 AND futures_notional >= 0 AND leverage > 0
            ),
        CONSTRAINT fk_risk_reservation_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE UNIQUE INDEX uq_active_risk_reservation_owner
    ON risk_reservation (environment, hashed_account, market_type, owner_key)
    WHERE state IN ('ACTIVE', 'SUBMITTED')
    """,
    """
    CREATE INDEX ix_active_risk_reservation_account
    ON risk_reservation (environment, hashed_account, state)
    """,
    """
    ALTER TABLE outbox_message
        ADD COLUMN exchange_order_id UUID,
        ADD COLUMN submission_sequence INTEGER DEFAULT 0 NOT NULL,
        ADD COLUMN request_started_at TIMESTAMP WITH TIME ZONE
    """,
    """
    ALTER TABLE outbox_message
        DROP CONSTRAINT ck_outbox_message_nonnegative_epochs,
        ADD CONSTRAINT ck_outbox_message_nonnegative_epochs
            CHECK (
                live_epoch >= 0 AND risk_policy_epoch >= 0
                AND fencing_token >= 0 AND attempt >= 0 AND submission_sequence >= 0
            ),
        ADD CONSTRAINT fk_outbox_message_exchange_order_id_exchange_order
            FOREIGN KEY (exchange_order_id)
            REFERENCES exchange_order (exchange_order_id) ON DELETE RESTRICT
    """,
    """
    CREATE UNIQUE INDEX uq_outbox_gate_exchange_order
    ON outbox_message (exchange_order_id)
    WHERE kind = 'GATE_ORDER'
    """,
    """
    CREATE UNIQUE INDEX uq_outbox_gate_submission_sequence
    ON outbox_message (intent_id, submission_sequence)
    WHERE kind = 'GATE_ORDER'
    """,
    """
    CREATE INDEX ix_outbox_intent_submission
    ON outbox_message (intent_id, submission_sequence, state)
    """,
    """
    ALTER TABLE exchange_order
        RENAME COLUMN quantity TO requested_venue_quantity
    """,
    """
    ALTER TABLE exchange_order
        RENAME COLUMN state TO venue_state
    """,
    """
    ALTER TABLE exchange_order
        ADD COLUMN venue_quantity_unit VARCHAR(16),
        ADD COLUMN quanto_multiplier NUMERIC(38, 18),
        ADD COLUMN cumulative_venue_fill NUMERIC(38, 18) DEFAULT 0 NOT NULL,
        ADD COLUMN finish_as VARCHAR(64),
        ADD COLUMN terminal_at TIMESTAMP WITH TIME ZONE,
        ADD COLUMN last_reconciled_at TIMESTAMP WITH TIME ZONE
    """,
    """
    UPDATE exchange_order AS venue_order
    SET
        venue_quantity_unit = CASE
            WHEN intent.market_type = 'SPOT' THEN 'BASE_ASSET'
            ELSE 'CONTRACT'
        END,
        quanto_multiplier = CASE
            WHEN intent.market_type = 'SPOT' THEN 1
            ELSE NULL
        END
    FROM order_intent AS intent
    WHERE intent.intent_id = venue_order.intent_id
    """,
    """
    ALTER TABLE exchange_order
        ALTER COLUMN venue_quantity_unit SET NOT NULL,
        DROP CONSTRAINT ck_exchange_order_positive_quantity_version,
        ADD CONSTRAINT ck_exchange_order_positive_quantity_version
            CHECK (
                requested_venue_quantity > 0
                AND cumulative_venue_fill >= 0
                AND version >= 0
            ),
        ADD CONSTRAINT ck_exchange_order_quantity_unit
            CHECK (venue_quantity_unit IN ('BASE_ASSET', 'CONTRACT')),
        ADD CONSTRAINT ck_exchange_order_quantity_multiplier
            CHECK (
                (venue_quantity_unit <> 'BASE_ASSET' OR quanto_multiplier IS NULL
                    OR quanto_multiplier = 1)
                AND (quanto_multiplier IS NULL OR quanto_multiplier > 0)
            )
    """,
    """
    ALTER TABLE exchange_order_update
        RENAME COLUMN state TO venue_state
    """,
    """
    ALTER TABLE exchange_order_update
        RENAME COLUMN cumulative_fill TO cumulative_venue_fill
    """,
    """
    ALTER TABLE exchange_order_update
        ADD COLUMN evidence_source VARCHAR(24) DEFAULT 'POST_RESPONSE' NOT NULL,
        ADD COLUMN result_hash VARCHAR(71),
        DROP CONSTRAINT ck_exchange_order_update_nonnegative_values,
        ADD CONSTRAINT ck_exchange_order_update_nonnegative_values
            CHECK (exchange_version >= 0 AND cumulative_venue_fill >= 0),
        ADD CONSTRAINT ck_exchange_order_update_evidence_source
            CHECK (evidence_source IN ('POST_RESPONSE', 'AUTHORITATIVE_READ')),
        ADD CONSTRAINT uq_exchange_order_update_result_hash
            UNIQUE (exchange_order_id, result_hash)
    """,
    """
    ALTER TABLE fill
        RENAME COLUMN quantity TO venue_quantity
    """,
    """
    ALTER TABLE fill
        ADD COLUMN quantity_unit VARCHAR(16),
        ADD COLUMN quote_quantity NUMERIC(38, 18),
        ADD COLUMN close_venue_quantity NUMERIC(38, 18),
        ADD COLUMN liquidity_role VARCHAR(16),
        ADD COLUMN settle_currency VARCHAR(32),
        ADD COLUMN point_fee_amount NUMERIC(38, 18) DEFAULT 0 NOT NULL,
        ADD COLUMN point_fee_currency VARCHAR(32),
        ADD COLUMN gt_fee_amount NUMERIC(38, 18) DEFAULT 0 NOT NULL,
        ADD COLUMN gt_fee_currency VARCHAR(32),
        ADD COLUMN rebate_amount NUMERIC(38, 18) DEFAULT 0 NOT NULL,
        ADD COLUMN rebate_currency VARCHAR(32)
    """,
    """
    UPDATE fill AS venue_fill
    SET quantity_unit = CASE
        WHEN intent.market_type = 'SPOT' THEN 'BASE_ASSET'
        ELSE 'CONTRACT'
    END
    FROM order_intent AS intent
    WHERE intent.intent_id = venue_fill.intent_id
    """,
    """
    ALTER TABLE fill
        ALTER COLUMN quantity_unit SET NOT NULL,
        DROP CONSTRAINT ck_fill_positive_price_quantity,
        ADD CONSTRAINT ck_fill_positive_price_quantity
            CHECK (
                price > 0 AND venue_quantity > 0
                AND (quote_quantity IS NULL OR quote_quantity >= 0)
                AND (close_venue_quantity IS NULL OR close_venue_quantity >= 0)
            ),
        ADD CONSTRAINT ck_fill_quantity_unit
            CHECK (quantity_unit IN ('BASE_ASSET', 'CONTRACT')),
        ADD CONSTRAINT ck_fill_nonnegative_costs
            CHECK (
                point_fee_amount >= 0 AND gt_fee_amount >= 0 AND rebate_amount >= 0
            )
    """,
    """
    ALTER TABLE protection_generation
        ADD COLUMN quantity_unit VARCHAR(16),
        ADD COLUMN next_exit_sequence BIGINT DEFAULT 0 NOT NULL,
        ADD COLUMN active_stop_exchange_order_id UUID,
        ADD COLUMN pending_stop_exchange_order_id UUID,
        ADD COLUMN updated_at TIMESTAMP WITH TIME ZONE
    """,
    """
    UPDATE protection_generation AS protection
    SET quantity_unit = CASE
        WHEN intent.market_type = 'SPOT' THEN 'BASE_ASSET'
        ELSE 'CONTRACT'
    END
    FROM order_intent AS intent
    WHERE intent.intent_id = protection.intent_id
    """,
    """
    ALTER TABLE protection_generation
        ALTER COLUMN quantity_unit SET NOT NULL,
        DROP CONSTRAINT ck_protection_generation_nonnegative_values,
        ADD CONSTRAINT ck_protection_generation_nonnegative_values
            CHECK (
                generation >= 0 AND fencing_token >= 0
                AND protected_quantity >= 0 AND stop_trigger > 0
                AND next_exit_sequence >= 0
            ),
        ADD CONSTRAINT ck_protection_generation_quantity_unit
            CHECK (quantity_unit IN ('BASE_ASSET', 'CONTRACT')),
        ADD CONSTRAINT fk_protection_generation_active_stop_exchange_order_id_exchange_order
            FOREIGN KEY (active_stop_exchange_order_id)
            REFERENCES exchange_order (exchange_order_id) ON DELETE RESTRICT,
        ADD CONSTRAINT fk_protection_generation_pending_stop_exchange_order_id_exchange_order
            FOREIGN KEY (pending_stop_exchange_order_id)
            REFERENCES exchange_order (exchange_order_id) ON DELETE RESTRICT
    """,
    """
    CREATE UNIQUE INDEX uq_active_protection_generation
    ON protection_generation (intent_id)
    WHERE state NOT IN ('CLOSED', 'SUPERSEDED')
    """,
    """
    ALTER TABLE exit_attempt
        ADD COLUMN quantity_unit VARCHAR(16),
        ADD COLUMN reduce_only BOOLEAN DEFAULT FALSE NOT NULL
    """,
    """
    UPDATE exit_attempt AS attempt
    SET quantity_unit = CASE
        WHEN intent.market_type = 'SPOT' THEN 'BASE_ASSET'
        ELSE 'CONTRACT'
    END
    FROM order_intent AS intent
    WHERE intent.intent_id = attempt.intent_id
    """,
    """
    ALTER TABLE exit_attempt
        ALTER COLUMN quantity_unit SET NOT NULL,
        ADD CONSTRAINT ck_exit_attempt_quantity_unit
            CHECK (quantity_unit IN ('BASE_ASSET', 'CONTRACT'))
    """,
    """
    CREATE TABLE telegram_update_receipt (
        receipt_id UUID NOT NULL,
        update_id BIGINT NOT NULL,
        update_kind VARCHAR(32) NOT NULL,
        callback_query_id VARCHAR(71),
        telegram_receipt_ref VARCHAR(71) NOT NULL,
        principal_ref VARCHAR(71) NOT NULL,
        chat_ref VARCHAR(71) NOT NULL,
        processing_state VARCHAR(32) NOT NULL,
        received_at TIMESTAMP WITH TIME ZONE NOT NULL,
        committed_at TIMESTAMP WITH TIME ZONE,
        CONSTRAINT pk_telegram_update_receipt PRIMARY KEY (receipt_id),
        CONSTRAINT uq_telegram_update_receipt_update_id UNIQUE (update_id),
        CONSTRAINT uq_telegram_update_receipt_callback_query_id UNIQUE (callback_query_id),
        CONSTRAINT uq_telegram_update_receipt_telegram_receipt_ref
            UNIQUE (telegram_receipt_ref),
        CONSTRAINT ck_telegram_update_receipt_nonnegative_update_id
            CHECK (update_id >= 0),
        CONSTRAINT ck_telegram_update_receipt_callback_query_ref
            CHECK (
                callback_query_id IS NULL
                OR callback_query_id ~ '^sha256:[0-9a-f]{64}$'
            ),
        CONSTRAINT ck_telegram_update_receipt_processing_state
            CHECK (
                processing_state IN (
                    'RECEIVED', 'REJECTED', 'PREVIEW_ISSUED', 'INTENT_PERSISTED'
                )
            ),
        CONSTRAINT ck_telegram_update_receipt_committed_state
            CHECK (
                (processing_state = 'RECEIVED' AND committed_at IS NULL)
                OR (processing_state <> 'RECEIVED' AND committed_at IS NOT NULL)
            )
    )
    """,
    """
    CREATE TABLE manual_preview (
        preview_id UUID NOT NULL,
        telegram_receipt_ref VARCHAR(71) NOT NULL,
        preview_hash VARCHAR(71) NOT NULL,
        parser_result_hash VARCHAR(71) NOT NULL,
        canonical_preview BYTEA NOT NULL,
        execution_attestation_id VARCHAR(71) NOT NULL,
        live_epoch BIGINT NOT NULL,
        risk_policy_epoch BIGINT NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        principal_ref VARCHAR(71) NOT NULL,
        chat_ref VARCHAR(71) NOT NULL,
        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_manual_preview PRIMARY KEY (preview_id),
        CONSTRAINT uq_manual_preview_telegram_receipt_ref UNIQUE (telegram_receipt_ref),
        CONSTRAINT uq_manual_preview_preview_hash UNIQUE (preview_hash),
        CONSTRAINT ck_manual_preview_nonnegative_epochs
            CHECK (live_epoch >= 0 AND risk_policy_epoch >= 0),
        CONSTRAINT ck_manual_preview_positive_ttl CHECK (expires_at > created_at),
        CONSTRAINT fk_manual_preview_telegram_receipt_ref_telegram_update_receipt
            FOREIGN KEY (telegram_receipt_ref)
            REFERENCES telegram_update_receipt (telegram_receipt_ref) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE manual_confirmation (
        confirmation_id UUID NOT NULL,
        preview_id UUID NOT NULL,
        nonce_hash VARCHAR(71) NOT NULL,
        telegram_receipt_ref VARCHAR(71) NOT NULL,
        state VARCHAR(16) NOT NULL,
        intent_id UUID,
        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
        consumed_at TIMESTAMP WITH TIME ZONE,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        version BIGINT DEFAULT 0 NOT NULL,
        CONSTRAINT pk_manual_confirmation PRIMARY KEY (confirmation_id),
        CONSTRAINT uq_manual_confirmation_preview_nonce UNIQUE (preview_id, nonce_hash),
        CONSTRAINT uq_manual_confirmation_telegram_receipt_ref
            UNIQUE (telegram_receipt_ref),
        CONSTRAINT uq_manual_confirmation_intent_id UNIQUE (intent_id),
        CONSTRAINT ck_manual_confirmation_state
            CHECK (state IN ('PENDING', 'CONSUMED', 'EXPIRED', 'INVALIDATED')),
        CONSTRAINT ck_manual_confirmation_positive_ttl_version
            CHECK (expires_at > created_at AND version >= 0),
        CONSTRAINT ck_manual_confirmation_consumption_state
            CHECK (
                (
                    state = 'CONSUMED' AND consumed_at IS NOT NULL
                    AND intent_id IS NOT NULL
                )
                OR (
                    state <> 'CONSUMED' AND consumed_at IS NULL
                    AND intent_id IS NULL
                )
            ),
        CONSTRAINT fk_manual_confirmation_preview_id_manual_preview
            FOREIGN KEY (preview_id)
            REFERENCES manual_preview (preview_id) ON DELETE RESTRICT,
        CONSTRAINT fk_manual_confirmation_telegram_receipt_ref_telegram_update_receipt
            FOREIGN KEY (telegram_receipt_ref)
            REFERENCES telegram_update_receipt (telegram_receipt_ref) ON DELETE RESTRICT,
        CONSTRAINT fk_manual_confirmation_intent_id_order_intent
            FOREIGN KEY (intent_id) REFERENCES order_intent (intent_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE execution_control (
        execution_control_id UUID NOT NULL,
        environment VARCHAR(16) NOT NULL,
        hashed_account VARCHAR(71) NOT NULL,
        execution_attestation_id VARCHAR(71) NOT NULL,
        live_state VARCHAR(16) NOT NULL,
        live_epoch BIGINT NOT NULL,
        risk_policy_epoch BIGINT NOT NULL,
        state VARCHAR(32) NOT NULL,
        incident_epoch BIGINT NOT NULL,
        reason VARCHAR(64) NOT NULL,
        version BIGINT NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_execution_control PRIMARY KEY (execution_control_id),
        CONSTRAINT uq_execution_control_account UNIQUE (environment, hashed_account),
        CONSTRAINT ck_execution_control_environment
            CHECK (environment IN ('TESTNET', 'LIVE')),
        CONSTRAINT ck_execution_control_state
            CHECK (state IN ('RUNNING', 'PAUSE_NEW_EXPOSURE', 'LATCHED_CRITICAL')),
        CONSTRAINT ck_execution_control_nonnegative_epochs
            CHECK (
                live_epoch >= 0 AND risk_policy_epoch >= 0
                AND incident_epoch >= 0 AND version >= 0
            )
    )
    """,
    """
    CREATE TABLE execution_incident (
        incident_id UUID NOT NULL,
        execution_control_id UUID NOT NULL,
        correlation_ref VARCHAR(71) NOT NULL,
        reason VARCHAR(64) NOT NULL,
        state VARCHAR(16) NOT NULL,
        opened_at TIMESTAMP WITH TIME ZONE NOT NULL,
        resolved_at TIMESTAMP WITH TIME ZONE,
        CONSTRAINT pk_execution_incident PRIMARY KEY (incident_id),
        CONSTRAINT uq_execution_incident_identity
            UNIQUE (execution_control_id, correlation_ref, reason),
        CONSTRAINT ck_execution_incident_state CHECK (state IN ('OPEN', 'RESOLVED')),
        CONSTRAINT ck_execution_incident_resolution_state
            CHECK (
                (state = 'OPEN' AND resolved_at IS NULL)
                OR (
                    state = 'RESOLVED' AND resolved_at IS NOT NULL
                    AND resolved_at >= opened_at
                )
            ),
        CONSTRAINT fk_execution_incident_execution_control_id_execution_control
            FOREIGN KEY (execution_control_id)
            REFERENCES execution_control (execution_control_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE order_reconciliation (
        exchange_order_id UUID NOT NULL,
        next_poll_at TIMESTAMP WITH TIME ZONE,
        lease_owner VARCHAR(200),
        lease_until TIMESTAMP WITH TIME ZONE,
        fencing_token BIGINT DEFAULT 0 NOT NULL,
        fill_stable_after TIMESTAMP WITH TIME ZONE,
        last_snapshot_hash VARCHAR(71),
        same_snapshot_count INTEGER DEFAULT 0 NOT NULL,
        last_error_label VARCHAR(64),
        last_polled_at TIMESTAMP WITH TIME ZONE,
        completed_at TIMESTAMP WITH TIME ZONE,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
        CONSTRAINT pk_order_reconciliation PRIMARY KEY (exchange_order_id),
        CONSTRAINT ck_order_reconciliation_nonnegative_fence_count
            CHECK (fencing_token >= 0 AND same_snapshot_count >= 0),
        CONSTRAINT ck_order_reconciliation_lease_pair
            CHECK (
                (lease_owner IS NULL AND lease_until IS NULL)
                OR (lease_owner IS NOT NULL AND lease_until IS NOT NULL)
            ),
        CONSTRAINT ck_order_reconciliation_completion_state
            CHECK (
                completed_at IS NULL
                OR (
                    next_poll_at IS NULL
                    AND lease_owner IS NULL
                    AND lease_until IS NULL
                )
            ),
        CONSTRAINT fk_order_reconciliation_exchange_order_id_exchange_order
            FOREIGN KEY (exchange_order_id)
            REFERENCES exchange_order (exchange_order_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE INDEX ix_order_reconciliation_due
    ON order_reconciliation (next_poll_at)
    WHERE completed_at IS NULL
    """,
)

DOWNGRADE_SQL = (
    "DROP TABLE order_reconciliation",
    "DROP TABLE execution_incident",
    "DROP TABLE manual_confirmation",
    "DROP TABLE manual_preview",
    "DROP TABLE telegram_update_receipt",
    "DROP TABLE execution_control",
    "DROP INDEX uq_active_protection_generation",
    """
    ALTER TABLE exit_attempt
        DROP CONSTRAINT ck_exit_attempt_quantity_unit,
        DROP COLUMN reduce_only,
        DROP COLUMN quantity_unit
    """,
    """
    ALTER TABLE protection_generation
        DROP CONSTRAINT fk_protection_generation_pending_stop_exchange_order_id_exchange_order,
        DROP CONSTRAINT fk_protection_generation_active_stop_exchange_order_id_exchange_order,
        DROP CONSTRAINT ck_protection_generation_quantity_unit,
        DROP CONSTRAINT ck_protection_generation_nonnegative_values,
        ADD CONSTRAINT ck_protection_generation_nonnegative_values
            CHECK (
                generation >= 0 AND fencing_token >= 0
                AND protected_quantity >= 0 AND stop_trigger > 0
            ),
        DROP COLUMN updated_at,
        DROP COLUMN pending_stop_exchange_order_id,
        DROP COLUMN active_stop_exchange_order_id,
        DROP COLUMN next_exit_sequence,
        DROP COLUMN quantity_unit
    """,
    """
    ALTER TABLE fill
        DROP CONSTRAINT ck_fill_nonnegative_costs,
        DROP CONSTRAINT ck_fill_quantity_unit,
        DROP CONSTRAINT ck_fill_positive_price_quantity,
        ADD CONSTRAINT ck_fill_positive_price_quantity
            CHECK (price > 0 AND venue_quantity > 0),
        DROP COLUMN rebate_currency,
        DROP COLUMN rebate_amount,
        DROP COLUMN gt_fee_currency,
        DROP COLUMN gt_fee_amount,
        DROP COLUMN point_fee_currency,
        DROP COLUMN point_fee_amount,
        DROP COLUMN settle_currency,
        DROP COLUMN liquidity_role,
        DROP COLUMN close_venue_quantity,
        DROP COLUMN quote_quantity,
        DROP COLUMN quantity_unit
    """,
    "ALTER TABLE fill RENAME COLUMN venue_quantity TO quantity",
    """
    ALTER TABLE exchange_order_update
        DROP CONSTRAINT uq_exchange_order_update_result_hash,
        DROP CONSTRAINT ck_exchange_order_update_evidence_source,
        DROP CONSTRAINT ck_exchange_order_update_nonnegative_values,
        ADD CONSTRAINT ck_exchange_order_update_nonnegative_values
            CHECK (exchange_version >= 0 AND cumulative_venue_fill >= 0),
        DROP COLUMN result_hash,
        DROP COLUMN evidence_source
    """,
    """
    ALTER TABLE exchange_order_update
        RENAME COLUMN cumulative_venue_fill TO cumulative_fill
    """,
    "ALTER TABLE exchange_order_update RENAME COLUMN venue_state TO state",
    """
    ALTER TABLE exchange_order
        DROP CONSTRAINT ck_exchange_order_quantity_multiplier,
        DROP CONSTRAINT ck_exchange_order_quantity_unit,
        DROP CONSTRAINT ck_exchange_order_positive_quantity_version,
        ADD CONSTRAINT ck_exchange_order_positive_quantity_version
            CHECK (requested_venue_quantity > 0 AND version >= 0),
        DROP COLUMN last_reconciled_at,
        DROP COLUMN terminal_at,
        DROP COLUMN finish_as,
        DROP COLUMN cumulative_venue_fill,
        DROP COLUMN quanto_multiplier,
        DROP COLUMN venue_quantity_unit
    """,
    "ALTER TABLE exchange_order RENAME COLUMN venue_state TO state",
    "ALTER TABLE exchange_order RENAME COLUMN requested_venue_quantity TO quantity",
    "DROP INDEX ix_outbox_intent_submission",
    "DROP INDEX uq_outbox_gate_submission_sequence",
    "DROP INDEX uq_outbox_gate_exchange_order",
    """
    ALTER TABLE outbox_message
        DROP CONSTRAINT fk_outbox_message_exchange_order_id_exchange_order,
        DROP CONSTRAINT ck_outbox_message_nonnegative_epochs,
        ADD CONSTRAINT ck_outbox_message_nonnegative_epochs
            CHECK (
                live_epoch >= 0 AND risk_policy_epoch >= 0
                AND fencing_token >= 0 AND attempt >= 0
            ),
        DROP COLUMN request_started_at,
        DROP COLUMN submission_sequence,
        DROP COLUMN exchange_order_id
    """,
    "DROP TABLE risk_reservation",
    "DROP TABLE manual_order_payload",
)


def upgrade() -> None:
    """Apply the manual execution safety revision in dependency order."""
    for statement in UPGRADE_SQL:
        op.execute(statement)


def downgrade() -> None:
    """Remove only schema owned by this forward revision."""
    for statement in DOWNGRADE_SQL:
        op.execute(statement)
