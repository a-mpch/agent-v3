-- migrations/002_supplier_rut_resolution_cache.sql
--
-- SPEC §4.6 — persisted cache for the `resolve_supplier_rut` waterfall
-- (see `src/audit_agents/tools/supplier_rut.py`). Keyed by normalised
-- supplier name so repeated audit runs against the same provider skip
-- the DeQuienes round-trip.
--
-- TTL: none. RUTs don't change for existing entities; an auditor force-
-- refreshes by issuing `DELETE FROM supplier_rut_resolution_cache
-- WHERE supplier_name_norm = ...;` when DeQuienes has acquired a
-- previously-missing supplier.
--
-- Phase 7 ships the migration runner. Phase 5 exercises this file via
-- `tests/agents/test_migrations_apply.py` against a pytest-postgresql
-- DB; the `resolve_supplier_rut` tool in Phase 4 continues to use the
-- in-process `DiskCache` additively — production hits disk first, then
-- falls through to this table in Phase 7.

-- up:
CREATE TABLE IF NOT EXISTS supplier_rut_resolution_cache (
    supplier_name_norm    TEXT         PRIMARY KEY,
    resolved_rut          TEXT,
    confidence            NUMERIC(3,2) NOT NULL
        CHECK (confidence >= 0.00 AND confidence <= 1.00),
    method                TEXT         NOT NULL
        CHECK (method IN (
            'hint_verified',
            'chilecompra_exact',
            'dq_exact',
            'dq_fuzzy_ranked',
            'dq_prefix',
            'unresolved'
        )),
    candidates_considered INT          NOT NULL DEFAULT 0,
    resolved_at           TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_supplier_rut_resolution_cache_method
    ON supplier_rut_resolution_cache (method);

-- down:
DROP INDEX IF EXISTS ix_supplier_rut_resolution_cache_method;
DROP TABLE IF EXISTS supplier_rut_resolution_cache;
