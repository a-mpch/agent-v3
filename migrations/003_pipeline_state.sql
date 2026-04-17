-- migrations/003_pipeline_state.sql
--
-- SPEC §4.5 — per-stage checkpoint table. UPSERT keyed by
-- (job_id, stage_name) — Invariant I1. The runner (Phase 6
-- `src/audit_agents/pipeline/runner.py`) writes exactly one row per
-- stage per job; a replay is a single-row UPDATE.
--
-- Phase 6 ships this as a bare table without the FK to provider_jobs;
-- Phase 7 adds the FK + ON DELETE CASCADE once the full provider_jobs
-- DDL lands (Phase 7 owns the durable queue per SPEC §3.3).
--
-- Coverage target: the migration applies cleanly
-- against a fresh Postgres via pytest-postgresql; tests exercise it in
-- tests/pipeline/test_end_to_end.py + tests/lineage/test_locator.py.

-- up:
CREATE TABLE IF NOT EXISTS pipeline_state (
    job_id       BIGINT      NOT NULL,
    stage_name   TEXT        NOT NULL,
    output_json  JSONB       NOT NULL,
    dollars      NUMERIC(10,4) NOT NULL DEFAULT 0,
    model        TEXT,
    tokens_in    INT,
    tokens_out   INT,
    completed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, stage_name)
);

CREATE INDEX IF NOT EXISTS ix_pipeline_state_stage ON pipeline_state (stage_name);

-- down:
DROP INDEX IF EXISTS ix_pipeline_state_stage;
DROP TABLE IF EXISTS pipeline_state;
