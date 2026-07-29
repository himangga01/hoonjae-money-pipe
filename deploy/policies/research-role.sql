BEGIN;

CREATE ROLE money_pipe_research_only
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN NOREPLICATION NOBYPASSRLS;

DO $$
DECLARE
    runtime_password text;
BEGIN
    runtime_password := regexp_replace(
        pg_read_file('/run/secrets/research_postgres_password'),
        E'[\r\n]+$',
        ''
    );
    IF runtime_password = '' THEN
        RAISE EXCEPTION 'research runtime password is empty';
    END IF;
    EXECUTE format(
        'ALTER ROLE money_pipe_research_only PASSWORD %L',
        runtime_password
    );
END
$$;

CREATE SCHEMA IF NOT EXISTS research;
CREATE SCHEMA IF NOT EXISTS operational;

CREATE TABLE research.holdout_consumption (
    evaluation_id varchar(71) PRIMARY KEY,
    dataset_id varchar(71) NOT NULL,
    holdout_start timestamptz NOT NULL,
    holdout_end timestamptz NOT NULL,
    candidate_hash varchar(71) NOT NULL,
    risk_policy_hash varchar(71) NOT NULL,
    completed_trades integer NOT NULL,
    minimum_trades integer NOT NULL,
    receipt_hash varchar(71) NOT NULL UNIQUE,
    consumed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_research_holdout_dataset_interval
        UNIQUE (dataset_id, holdout_start, holdout_end),
    CONSTRAINT ck_research_holdout_range
        CHECK (holdout_end > holdout_start),
    CONSTRAINT ck_research_holdout_trade_minimum
        CHECK (minimum_trades > 0 AND completed_trades >= minimum_trades)
);

CREATE FUNCTION research.consume_holdout_once(
    p_evaluation_id varchar,
    p_dataset_id varchar,
    p_holdout_start timestamptz,
    p_holdout_end timestamptz,
    p_candidate_hash varchar,
    p_risk_policy_hash varchar,
    p_completed_trades integer,
    p_minimum_trades integer,
    p_receipt_hash varchar
) RETURNS varchar
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, research
AS $$
BEGIN
    IF p_evaluation_id !~ '^sha256:[0-9a-f]{64}$'
        OR p_dataset_id !~ '^sha256:[0-9a-f]{64}$'
        OR p_candidate_hash !~ '^sha256:[0-9a-f]{64}$'
        OR p_risk_policy_hash !~ '^sha256:[0-9a-f]{64}$'
        OR p_receipt_hash !~ '^sha256:[0-9a-f]{64}$'
        OR p_holdout_end <= p_holdout_start
        OR p_minimum_trades <= 0
        OR p_completed_trades < p_minimum_trades
    THEN
        RAISE EXCEPTION 'invalid_holdout_consumption_request';
    END IF;
    INSERT INTO research.holdout_consumption (
        evaluation_id,
        dataset_id,
        holdout_start,
        holdout_end,
        candidate_hash,
        risk_policy_hash,
        completed_trades,
        minimum_trades,
        receipt_hash
    ) VALUES (
        p_evaluation_id,
        p_dataset_id,
        p_holdout_start,
        p_holdout_end,
        p_candidate_hash,
        p_risk_policy_hash,
        p_completed_trades,
        p_minimum_trades,
        p_receipt_hash
    );
    RETURN p_receipt_hash;
END
$$;

REVOKE ALL ON FUNCTION research.consume_holdout_once(
    varchar,
    varchar,
    timestamptz,
    timestamptz,
    varchar,
    varchar,
    integer,
    integer,
    varchar
) FROM PUBLIC;

SELECT format(
    'REVOKE ALL ON DATABASE %I FROM money_pipe_research_only',
    current_database()
)
\gexec
SELECT format(
    'GRANT CONNECT ON DATABASE %I TO money_pipe_research_only',
    current_database()
)
\gexec

REVOKE ALL ON SCHEMA public FROM money_pipe_research_only;
REVOKE ALL ON SCHEMA operational FROM money_pipe_research_only;
REVOKE ALL ON ALL TABLES IN SCHEMA operational FROM money_pipe_research_only;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA operational FROM money_pipe_research_only;

DO $$
BEGIN
    IF to_regclass('operational.outbox_message') IS NOT NULL THEN
        EXECUTE 'REVOKE ALL ON TABLE operational.outbox_message FROM money_pipe_research_only';
    END IF;
    IF to_regclass('operational.promotion_decision') IS NOT NULL THEN
        EXECUTE 'REVOKE ALL ON TABLE operational.promotion_decision FROM money_pipe_research_only';
    END IF;
    IF to_regclass('operational.live_lock') IS NOT NULL THEN
        EXECUTE 'REVOKE ALL ON TABLE operational.live_lock FROM money_pipe_research_only';
    END IF;
END
$$;

GRANT USAGE ON SCHEMA research TO money_pipe_research_only;
GRANT SELECT ON ALL TABLES IN SCHEMA research TO money_pipe_research_only;
ALTER DEFAULT PRIVILEGES IN SCHEMA research
    GRANT SELECT ON TABLES TO money_pipe_research_only;
GRANT EXECUTE ON FUNCTION research.consume_holdout_once(
    varchar,
    varchar,
    timestamptz,
    timestamptz,
    varchar,
    varchar,
    integer,
    integer,
    varchar
) TO money_pipe_research_only;

COMMIT;
