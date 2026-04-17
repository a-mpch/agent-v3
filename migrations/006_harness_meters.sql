-- migrations/006_harness_meters.sql
--
-- SPEC §4.5 — daily counters for the supervisor + Prometheus exposition.
-- Primary key `(metric_name, metric_date)` lets the supervisor UPSERT a
-- single row per (metric, UTC day). A fresh day naturally rolls the cap
-- over because we only query WHERE metric_date = current_date.
--
-- metric_name conventions (SPEC §4.5 comment):
--   'daily_usd_spent', 'providers_completed', 'providers_failed',
--   'providers_cost_exceeded', 'dq_calls', 'dq_429s', 'dq_breaker_open_secs',
--   'llm_calls', 'llm_cache_hits'
-- No CHECK constraint on metric_name — Phase 8's supervisor owns the
-- taxonomy and the name list evolves as we add metrics.

-- up:
CREATE TABLE IF NOT EXISTS harness_meters (
    metric_name  TEXT        NOT NULL,
    metric_date  DATE        NOT NULL,
    value        NUMERIC     NOT NULL DEFAULT 0,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (metric_name, metric_date)
);

CREATE INDEX IF NOT EXISTS ix_harness_meters_date
    ON harness_meters (metric_date);

-- down:
DROP INDEX IF EXISTS ix_harness_meters_date;
DROP TABLE IF EXISTS harness_meters;
