-- migrations/005_provider_jobs.sql
--
-- SPEC §3.3 + §4.5 — durable job queue with lease + advisory-lock based
-- per-supplier serialization (Invariant I6).
--
-- The dequeue path (src/audit_agents/queue/ops.py::DEQUEUE_SQL) claims
-- a row via a CTE that combines:
--   1. candidate filter: status='queued' OR (status='running' AND lease
--      expired)
--   2. FOR UPDATE SKIP LOCKED — dodges row-locks from other workers
--   3. pg_try_advisory_xact_lock(hashtext(supplier_rut)) inside the
--      UPDATE predicate — prevents two workers from ever processing the
--      same supplier concurrently (SPEC §3.3 "Per-supplier serialization")
--
-- Phase 7 ships the minimal DDL without an ENUM type (CHECK instead)
-- because adding an ENUM complicates the Janitor-managed per-test DB
-- lifecycle (DROP DATABASE cascades the ENUM type, but recreating it
-- across flaky CI runs has bitten us in prior phases). The SPEC lists
-- `'dead'` as an ENUM value but the MVP state machine never emits it —
-- the supervisor either retries (→ queued) or gives up (→ failed) and
-- cost-exceeded is its own terminal; no pipeline code writes 'dead'.

-- up:
CREATE TABLE IF NOT EXISTS provider_jobs (
    id                 BIGSERIAL PRIMARY KEY,
    audit_run_id       UUID          NOT NULL,
    supplier_rut       TEXT          NOT NULL,
    fiscal_year        INT           NOT NULL,
    priority           INT           NOT NULL DEFAULT 5,
    status             TEXT          NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','done','failed','cost_exceeded')),
    lease_expires_at   TIMESTAMPTZ,
    worker_id          TEXT,
    attempts           INT           NOT NULL DEFAULT 0,
    enqueued_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    started_at         TIMESTAMPTZ,
    completed_at       TIMESTAMPTZ,
    error_note         TEXT,
    UNIQUE (audit_run_id, supplier_rut, fiscal_year)
);

-- Dequeue index: covers both fresh `queued` rows and `running` rows whose
-- lease has expired. Stale-lease recovery depends on this — without the
-- partial-index condition the planner falls back to seq-scan when stale
-- leases pile up in a large provider_jobs table.
CREATE INDEX IF NOT EXISTS ix_provider_jobs_dequeue
    ON provider_jobs (status, priority, id)
    WHERE status IN ('queued','running');

-- Supplementary lookup for the stale-lease scanner (supervisor sweep).
CREATE INDEX IF NOT EXISTS ix_provider_jobs_lease_expired
    ON provider_jobs (lease_expires_at)
    WHERE status = 'running';

-- down:
DROP INDEX IF EXISTS ix_provider_jobs_lease_expired;
DROP INDEX IF EXISTS ix_provider_jobs_dequeue;
DROP TABLE IF EXISTS provider_jobs;
