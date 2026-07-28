BEGIN;

CREATE ROLE money_pipe_research_only
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOLOGIN NOREPLICATION NOBYPASSRLS;

REVOKE ALL ON SCHEMA public FROM money_pipe_research_only;
REVOKE ALL ON SCHEMA operational FROM money_pipe_research_only;
REVOKE ALL ON ALL TABLES IN SCHEMA operational FROM money_pipe_research_only;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA operational FROM money_pipe_research_only;
REVOKE ALL ON TABLE operational.outbox_message FROM money_pipe_research_only;
REVOKE ALL ON TABLE operational.promotion_decision FROM money_pipe_research_only;
REVOKE ALL ON TABLE operational.live_lock FROM money_pipe_research_only;

GRANT USAGE ON SCHEMA research TO money_pipe_research_only;
GRANT SELECT ON ALL TABLES IN SCHEMA research TO money_pipe_research_only;
ALTER DEFAULT PRIVILEGES IN SCHEMA research
    GRANT SELECT ON TABLES TO money_pipe_research_only;

COMMIT;
