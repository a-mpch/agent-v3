-- migrations/008_pipeline_state_extend.sql
--
-- SPEC §4.5 — extend the Phase-6 `pipeline_state` DDL (migration 003)
-- with a FK to the Phase-7 `provider_jobs.id`. The SPEC requires
-- `REFERENCES provider_jobs(id) ON DELETE CASCADE` so that a
-- `DELETE FROM provider_jobs WHERE id = $1` cleans up per-stage
-- checkpoints too (Phase 8 supervisor prunes dead-weight rows after
-- a TTL). Migration 003 shipped without the FK because Phase 6 had
-- only a minimal provider_jobs DDL in the test conftest.
--
-- Using `NOT VALID` + `VALIDATE CONSTRAINT` keeps the add step fast
-- on a populated DB (VALIDATE is a SELECT scan, not an exclusive
-- lock); VALIDATE still runs so we keep the integrity guarantee.
-- Any existing pipeline_state row pointing at a missing provider_job
-- row would fail VALIDATE — such rows are impossible in a fresh
-- Phase-7 install.

-- up:
ALTER TABLE pipeline_state
    ADD CONSTRAINT pipeline_state_job_fk
    FOREIGN KEY (job_id) REFERENCES provider_jobs(id) ON DELETE CASCADE
    NOT VALID;

ALTER TABLE pipeline_state
    VALIDATE CONSTRAINT pipeline_state_job_fk;

-- down:
ALTER TABLE pipeline_state DROP CONSTRAINT IF EXISTS pipeline_state_job_fk;
