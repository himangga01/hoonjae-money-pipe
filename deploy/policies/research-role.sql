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

COMMIT;
