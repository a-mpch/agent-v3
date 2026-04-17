-- migrations/004_audit_results.sql
--
-- SPEC §4.5 — final per-provider audit result. One row per
-- (supplier_rut, fiscal_year, audit_run_id); replays with the same
-- `audit_run_id` UPSERT the row, replays with a different
-- `audit_run_id` append a new row (H3 idempotency, SPEC §7.3).
--
-- Phase 6 ships the table with the core columns the runner writes
-- today: `aggregate_severity`, `profile_json`, `opinions` (council
-- verdict JSONB with all 6 opinions ordered by (round, personality)),
-- `provider_profile` (summarizer output), `total_dollars`, `note`.
--
-- `prompt_versions` / `model_versions` JSONB columns land in Phase 7
-- once the LLM cache wraps every Runner.run; for Phase 6 they are
-- NULL-allowed so the end-to-end test under mock Runners can elide
-- them. Phase 7 will ALTER COLUMN them to NOT NULL.

-- up:
CREATE TABLE IF NOT EXISTS audit_results (
    id                  BIGSERIAL PRIMARY KEY,
    audit_run_id        UUID        NOT NULL,
    supplier_rut        TEXT        NOT NULL,
    fiscal_year         INT         NOT NULL,
    aggregate_severity  TEXT        NOT NULL
        CHECK (aggregate_severity IN (
            'NONE','LOW','MEDIUM','HIGH','CRITICAL','UNDETERMINED'
        )),
    profile_json        JSONB,
    opinions            JSONB,
    provider_profile    JSONB,
    total_dollars       NUMERIC(10,4),
    note                TEXT,
    prompt_versions     JSONB,
    model_versions      JSONB,
    completed_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (supplier_rut, fiscal_year, audit_run_id)
);

CREATE INDEX IF NOT EXISTS ix_audit_results_severity
    ON audit_results (aggregate_severity, fiscal_year);
CREATE INDEX IF NOT EXISTS ix_audit_results_rut
    ON audit_results (supplier_rut, fiscal_year);

-- down:
DROP INDEX IF EXISTS ix_audit_results_rut;
DROP INDEX IF EXISTS ix_audit_results_severity;
DROP TABLE IF EXISTS audit_results;
