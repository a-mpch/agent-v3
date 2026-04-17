-- migrations/001_dipres_supplier_aliases.sql
--
-- SPEC §5.3 B4 — canonical-RUT / allowed-counterpart-RUT alias table.
--
-- Ships EMPTY in v0.3 MVP. Rows are added reactively by human review as
-- auditors whitelist known-legitimate factoring assignees, subsidiaries,
-- and post-merger successor entities. An optional v2 automation will
-- proactively insert hints from the UBO graph with `source='dq_graph'`
-- at confidence 0.5, pending human promotion to 1.0.
--
-- The detection predicate in SPEC §5.3 adds a defensive
-- `UNION SELECT oc.supplier_rut` so that an empty alias table still
-- recognises the supplier's own RUT as an allowed counterpart; no seed
-- row is therefore necessary.
--
-- Phase 7 ships the migration runner that invokes this file. For Phase 5
-- the `tests/agents/test_migrations_apply.py` suite reads the up-section
-- below and applies it to a fresh Postgres via pytest-postgresql.

-- up:
CREATE TABLE IF NOT EXISTS dipres_supplier_aliases (
    canonical_rut           TEXT         NOT NULL,
    allowed_counterpart_rut TEXT         NOT NULL,
    source                  TEXT         NOT NULL
        CHECK (source IN ('human_review', 'dq_graph')),
    confidence              NUMERIC(3,2) NOT NULL DEFAULT 1.00
        CHECK (confidence >= 0.00 AND confidence <= 1.00),
    notes                   TEXT,
    created_at              TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (canonical_rut, allowed_counterpart_rut)
);

CREATE INDEX IF NOT EXISTS ix_dipres_supplier_aliases_canonical
    ON dipres_supplier_aliases (canonical_rut);

-- Seed intentionally empty (MVP reactive-population model, SPEC §5.3).

-- down:
DROP INDEX IF EXISTS ix_dipres_supplier_aliases_canonical;
DROP TABLE IF EXISTS dipres_supplier_aliases;
