-- migrations/009_roles.sql
--
-- SPEC §7.7 — Postgres role separation (compensating control for the
-- "RUTs-raw" policy shift, replacing the v0.2 masking scanner). Three
-- LOGIN roles with disjoint privileges:
--
--   audit_migrator   → DDL only. Runs the migration chain. Owns schema.
--   audit_app        → DML on app-owned tables (provider_jobs,
--                      pipeline_state, audit_results, harness_meters,
--                      llm_cache, dipres_supplier_aliases,
--                      supplier_rut_resolution_cache).
--                      NO DDL. Read-only on source DBs (that gate is set
--                      at session level on the connector pools, not via
--                      GRANT, because chilecompra / ministries / dipres
--                      live on separate containers).
--   audit_reader     → SELECT only on app-owned tables. Used by the
--                      auditor read CLI (`audit-agents results`).
--
-- Passwords are intentionally not set by this migration. Runtime
-- environments must provision role credentials outside version control
-- before using these LOGIN roles (§7.6 "Secret management"). Tests may
-- assign fixture-only passwords in their own isolated databases.
--
-- Idempotency: each role creation is wrapped in a DO $$ ... $$ block
-- that no-ops when the role already exists. Grants are CREATE-or-replace
-- semantics so re-running the migration is safe.

-- up:
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_migrator') THEN
        CREATE ROLE audit_migrator LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_app') THEN
        CREATE ROLE audit_app LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_reader') THEN
        CREATE ROLE audit_reader LOGIN;
    END IF;
END
$$;

-- Schema / sequence usage. `audit_app` must be able to INSERT into
-- BIGSERIAL columns (provider_jobs, audit_results) — which requires
-- USAGE on the implicit sequences. Grant on ALL SEQUENCES covers every
-- existing + future identity column.
GRANT USAGE ON SCHEMA public TO audit_app, audit_reader;
-- Migrator is the DDL authority — it needs CREATE on the schema, not
-- just USAGE. Without CREATE the role can own existing tables but
-- cannot add new ones, which would defeat the migration-channel role.
GRANT USAGE, CREATE ON SCHEMA public TO audit_migrator;

-- Migrator is the DDL owner — make it the table owner where possible
-- so future ALTER TABLE statements can ride this role.
ALTER TABLE provider_jobs                 OWNER TO audit_migrator;
ALTER TABLE pipeline_state                OWNER TO audit_migrator;
ALTER TABLE audit_results                 OWNER TO audit_migrator;
ALTER TABLE harness_meters                OWNER TO audit_migrator;
ALTER TABLE llm_cache                     OWNER TO audit_migrator;
ALTER TABLE dipres_supplier_aliases       OWNER TO audit_migrator;
ALTER TABLE supplier_rut_resolution_cache OWNER TO audit_migrator;

-- App-level DML privileges. The table list mirrors the 7 app-owned tables
-- documented in the header comment: provider_jobs / pipeline_state /
-- audit_results / harness_meters / llm_cache / dipres_supplier_aliases /
-- supplier_rut_resolution_cache. Any drift here (omitting a new table)
-- silently breaks writes from the harness — F2 regression.
GRANT SELECT, INSERT, UPDATE, DELETE
    ON provider_jobs,
       pipeline_state,
       audit_results,
       harness_meters,
       llm_cache,
       dipres_supplier_aliases,
       supplier_rut_resolution_cache
    TO audit_app;
GRANT USAGE, SELECT, UPDATE
    ON ALL SEQUENCES IN SCHEMA public
    TO audit_app;

-- Auditor read-only. Same 7 tables — the read CLI must be able to
-- surface every app-owned record an auditor needs, including the
-- alias table (to explain mismatch suppressions) and the rut
-- resolution cache (to audit the waterfall's decisions).
GRANT SELECT
    ON provider_jobs,
       pipeline_state,
       audit_results,
       harness_meters,
       llm_cache,
       dipres_supplier_aliases,
       supplier_rut_resolution_cache
    TO audit_reader;

-- Default privileges for future tables created by `audit_migrator`.
-- Without this, new tables added by a later migration would not inherit
-- the same grants. The `ALTER DEFAULT PRIVILEGES FOR ROLE` syntax is
-- scoped to the migrator so it only applies to DDL authored under that
-- role — protecting the invariant that `audit_app` cannot grant itself
-- new permissions by creating new tables.
ALTER DEFAULT PRIVILEGES FOR ROLE audit_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO audit_app;
ALTER DEFAULT PRIVILEGES FOR ROLE audit_migrator IN SCHEMA public
    GRANT SELECT ON TABLES TO audit_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE audit_migrator IN SCHEMA public
    GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO audit_app;

-- down:
-- Revoke + drop is tricky because psql refuses to drop a role that owns
-- objects. The down path restores `postgres` superuser ownership and
-- then drops the roles. This is best-effort — operators normally leave
-- the roles in place and only revoke grants.
REVOKE ALL ON ALL TABLES    IN SCHEMA public FROM audit_app, audit_reader;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM audit_app;
REVOKE USAGE ON SCHEMA public FROM audit_app, audit_reader, audit_migrator;
ALTER TABLE IF EXISTS provider_jobs  OWNER TO postgres;
ALTER TABLE IF EXISTS pipeline_state OWNER TO postgres;
ALTER TABLE IF EXISTS audit_results  OWNER TO postgres;
ALTER TABLE IF EXISTS harness_meters OWNER TO postgres;
ALTER TABLE IF EXISTS llm_cache      OWNER TO postgres;
DROP ROLE IF EXISTS audit_app;
DROP ROLE IF EXISTS audit_reader;
DROP ROLE IF EXISTS audit_migrator;
