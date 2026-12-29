-- Database roles of System Design Document, section 13.3. Run once as a superuser, per environment.
-- Pass the passwords as psql variables, taken from your secret store; never commit real ones.
-- Example: psql -v app_pw="'...'" -v migrate_pw="'...'" -v maint_pw="'...'" -d gateway -f deploy/db_roles.sql

CREATE ROLE gateway_migrate LOGIN PASSWORD :migrate_pw NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE gateway_app     LOGIN PASSWORD :app_pw     NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE gateway_maint   LOGIN PASSWORD :maint_pw   NOSUPERUSER NOCREATEDB NOCREATEROLE;

-- Backstop limits for every session of each role (the gateway also sets its own through the connection
-- options, DB_STATEMENT_TIMEOUT_MS and friends, which take precedence). A stuck transaction must not hold the
-- global audit lock or a row lock indefinitely. The maintenance role needs room for the retention purge,
-- the migrator for schema changes.
ALTER ROLE gateway_app     SET statement_timeout = '30s';
ALTER ROLE gateway_app     SET lock_timeout = '5s';
ALTER ROLE gateway_app     SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE gateway_maint   SET statement_timeout = '30min';
ALTER ROLE gateway_maint   SET lock_timeout = '30s';
ALTER ROLE gateway_maint   SET idle_in_transaction_session_timeout = '5min';
ALTER ROLE gateway_migrate SET statement_timeout = 0;
ALTER ROLE gateway_migrate SET lock_timeout = '60s';
ALTER ROLE gateway_migrate SET idle_in_transaction_session_timeout = '10min';

-- The migrator owns the schema. Run `manage.py migrate` as gateway_migrate, so the app role
-- owns nothing and cannot drop the audit trigger.
ALTER DATABASE gateway OWNER TO gateway_migrate;
GRANT CONNECT ON DATABASE gateway TO gateway_app, gateway_maint;
GRANT USAGE ON SCHEMA public TO gateway_app, gateway_maint;

-- After migrations (re-run after each deploy, or use ALTER DEFAULT PRIVILEGES below):
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO gateway_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO gateway_app;

-- Audit trail: append-only for the app (the trigger also rejects UPDATE/DELETE).
REVOKE UPDATE, DELETE, TRUNCATE ON primero_audit_event FROM gateway_app;

-- Purge and key-rotation jobs only, run as separate commands connected as gateway_maint: they
-- delete terminal operations and their attempts, null or re-encrypt held payloads, and delete
-- audit rows past retention (behind the trigger, which also requires primero.audit_purge = on).
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO gateway_maint;
REVOKE UPDATE, TRUNCATE ON primero_audit_event FROM gateway_maint;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO gateway_maint;

ALTER DEFAULT PRIVILEGES FOR ROLE gateway_migrate IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO gateway_app;
ALTER DEFAULT PRIVILEGES FOR ROLE gateway_migrate IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO gateway_app;
-- Note: default privileges also grant UPDATE/DELETE on future tables; the REVOKE above covers
-- the audit table once it exists. Re-run the REVOKE if the audit table is ever recreated.
