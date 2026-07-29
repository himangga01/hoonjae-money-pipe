"""Persist the last authoritative Gate position receipt applied to each intent."""

from alembic import op

revision = "0006_perpetual_target_position_receipt"
down_revision = "0005_research_evidence_hardening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the sequence-fenced perpetual position-receipt application row."""
    op.execute(
        """
        CREATE TABLE gate_position_receipt_application (
            intent_id UUID NOT NULL,
            environment VARCHAR(16) NOT NULL,
            hashed_account VARCHAR(71) NOT NULL,
            market_type VARCHAR(16) NOT NULL,
            symbol VARCHAR(64) NOT NULL,
            side VARCHAR(16) NOT NULL,
            venue_position_quantity NUMERIC(38, 18) NOT NULL,
            quantity_unit VARCHAR(16) NOT NULL,
            observed_at TIMESTAMP WITH TIME ZONE NOT NULL,
            source_hash VARCHAR(71) NOT NULL,
            source_sequence BIGINT NOT NULL,
            receipt_hash VARCHAR(71) NOT NULL,
            applied_target_revision BIGINT NOT NULL,
            applied_at TIMESTAMP WITH TIME ZONE NOT NULL,
            CONSTRAINT pk_gate_position_receipt_application
                PRIMARY KEY (intent_id),
            CONSTRAINT fk_gate_position_receipt_application_intent_id_order_intent
                FOREIGN KEY (intent_id)
                REFERENCES order_intent(intent_id)
                ON DELETE RESTRICT,
            CONSTRAINT uq_gate_position_receipt_hash
                UNIQUE (receipt_hash),
            CONSTRAINT ck_gate_position_receipt_application_environment
                CHECK (environment IN ('TESTNET', 'LIVE')),
            CONSTRAINT ck_gate_position_receipt_application_perpetual_contract
                CHECK (
                    market_type = 'PERPETUAL'
                    AND quantity_unit = 'CONTRACT'
                ),
            CONSTRAINT ck_gate_position_receipt_application_side
                CHECK (side IN ('LONG', 'SHORT')),
            CONSTRAINT ck_gate_position_receipt_application_nonnegative_values
                CHECK (
                    venue_position_quantity >= 0
                    AND source_sequence >= 0
                    AND applied_target_revision >= 0
                )
        )
        """
    )


def downgrade() -> None:
    """Remove the perpetual position-receipt application state."""
    op.execute("DROP TABLE gate_position_receipt_application")
