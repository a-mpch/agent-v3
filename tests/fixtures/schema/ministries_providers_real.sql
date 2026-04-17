-- tests/fixtures/schema/ministries_providers_real.sql
--
-- Real-schema DDL mirroring the live-probed shape of
-- ``ministries.providers`` (2026-04-20). Used by connector tests for
-- ``MinistriesRepo.list_providers_real`` and ``resolve_supplier_code``.
--
-- Column list + types reflect the live probe:
--
--   ministries.providers:
--     rut                    varchar(20) NOT NULL   (dash-free or dashed)
--     supplier_code          text                   (matches chilecompra.purchase_orders.supplier_code)
--     name                   text        NOT NULL
--     period_year            smallint    NOT NULL
--     total_amount_clp       numeric(22,2)
--     total_orders           integer
--     avg_order_amount_clp   numeric(22,2)
--     participated_tenders   integer
--     awarded_tenders        integer
--     rut_source             text                   (unused by connector but present upstream)
--     is_synthetic_rut       boolean     NOT NULL DEFAULT false
--
-- Upstream stores RUTs WITHOUT a dash (e.g. ``79690660K``). The
-- ``resolve_supplier_code`` query issues an IN ($dashed, $dashfree)
-- to tolerate both storage formats. Every seeded RUT below passes the
-- Chilean mod-11 check so pydantic ``RealProvider`` validation accepts
-- the row on the way out.
--
-- Canonical <-> dash-free RUT cheat-sheet for the seed below:
--   79690660-K   -> 79690660K     (Provider A — top spend 2025)
--   76086428-5   -> 760864285     (Provider B — mid spend 2025)
--   96929960-7   -> 969299607     (Provider C — low spend 2025)
--   11111111-1   -> 111111111     (Provider D — synthetic, excluded by default)
--   22222222-2   -> 222222222     (Provider E — prior year 2024, same RUT twice)
--
-- Seed shape covers every assertion in test_ministries_providers_real.py:
--   * Top-N ordering by total_amount_clp DESC (A > B > C in 2025)
--   * period_year filter (2024 rows do NOT show up for 2025 queries)
--   * is_synthetic_rut filter default (D hidden by default, visible when requested)
--   * resolve_supplier_code known/unknown RUTs
--   * resolve_supplier_code year-sensitivity (same RUT, different year -> different supplier_code)
--   * resolve_supplier_code multi-row-in-year preference (highest spend wins)

CREATE TABLE providers (
    rut                   VARCHAR(20)   NOT NULL,
    supplier_code         TEXT,
    name                  TEXT          NOT NULL,
    period_year           SMALLINT      NOT NULL,
    total_amount_clp      NUMERIC(22, 2),
    total_orders          INTEGER,
    avg_order_amount_clp  NUMERIC(22, 2),
    participated_tenders  INTEGER,
    awarded_tenders       INTEGER,
    rut_source            TEXT,
    is_synthetic_rut      BOOLEAN       NOT NULL DEFAULT FALSE
);
CREATE INDEX ix_providers_period      ON providers (period_year);
CREATE INDEX ix_providers_rut         ON providers (rut);
CREATE INDEX ix_providers_code        ON providers (supplier_code);

-- ---------------------------------------------------------------------------
-- Seed data.
--
-- 2025 rows (ordered by spend for top-N determinism):
--   Provider A: 500_000_000 CLP  -> supplier_code 'SC-A-2025'
--   Provider B: 300_000_000 CLP  -> supplier_code 'SC-B-2025'
--   Provider C: 100_000_000 CLP  -> supplier_code 'SC-C-2025'
--   Provider D:  50_000_000 CLP  -> is_synthetic_rut=TRUE, excluded by default
--
-- 2024 rows (for period_year-isolation tests):
--   Provider A in 2024: different supplier_code 'SC-A-2024', lower spend
--   Provider E in 2024: 'SC-E-2024-LOW' (500k) + 'SC-E-2024-HIGH' (900M) — two
--     rows for the same RUT/year so resolve_supplier_code's "highest spend
--     wins" tie-breaker is observable.
-- ---------------------------------------------------------------------------

INSERT INTO providers
  (rut, supplier_code, name, period_year, total_amount_clp,
   total_orders, avg_order_amount_clp, participated_tenders,
   awarded_tenders, rut_source, is_synthetic_rut)
VALUES
  -- 2025 rows — real RUTs, ordered by spend A > B > C > D.
  ('79690660K',  'SC-A-2025', 'ACME SA',       2025, 500000000.00, 50, 10000000.00, 20, 10, 'oc', FALSE),
  ('760864285',  'SC-B-2025', 'BETA SPA',      2025, 300000000.00, 30, 10000000.00, 15,  8, 'oc', FALSE),
  ('969299607',  'SC-C-2025', 'GAMMA LTDA',    2025, 100000000.00, 10, 10000000.00,  5,  2, 'oc', FALSE),
  -- Synthetic row — must be excluded by default.
  ('111111111',  'SC-D-2025', 'DELTA FAKE',    2025,  50000000.00,  5, 10000000.00,  2,  1, 'synthetic', TRUE),

  -- 2024 rows — supplier_code differs from 2025 for Provider A so
  -- resolve_supplier_code(year=2024) returns a DIFFERENT code than year=2025.
  ('79690660K',  'SC-A-2024', 'ACME SA',       2024, 200000000.00, 20, 10000000.00, 10,  5, 'oc', FALSE),

  -- 2024 Provider E — two rows same RUT+year, different spend. The
  -- resolver picks the row with the highest total_amount_clp.
  ('222222222',  'SC-E-2024-LOW',  'EPSILON LOW',  2024,    500000.00,  1,   500000.00,  1,  0, 'oc', FALSE),
  ('222222222',  'SC-E-2024-HIGH', 'EPSILON HIGH', 2024, 900000000.00, 90, 10000000.00, 40, 20, 'oc', FALSE);
