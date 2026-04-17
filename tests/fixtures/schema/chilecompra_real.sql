-- tests/fixtures/schema/chilecompra_real.sql
--
-- Real-schema DDL mirroring the live-probed shape of
-- ``chilecompra.purchase_orders`` (2026-04-20). Used by connector
-- tests for ``ChilecompraRepo.get_provider_orders_real``.
--
-- Crucial architectural fact: the real ``purchase_orders`` table has
-- NO ``supplier_rut`` column. Supplier identity is keyed by
-- ``supplier_code`` (Mercado Público internal ID, numeric-looking text
-- like ``1799964``). RUT resolution is a separate step owned by the
-- ministries.providers bridge — not this connector's responsibility.
--
-- Column list + types reflect the live probe subset used by the
-- query:
--
--   chilecompra.purchase_orders:
--     order_id         bigint       PRIMARY KEY
--     order_code       text                      (e.g. 'OC-2025-12345')
--     supplier_code    text         NOT NULL
--     supplier_name    text
--     total_amount_clp numeric(22,2) NOT NULL
--     created_at       date
--     sent_at          date         NOT NULL     (drives EXTRACT(YEAR) filter)
--     accepted_at      date
--     org_code         text                      (buyer ministry code)
--     org_name         text
--     name             text                      (OC title, e.g. 'Compra de…')
--     order_type       text         NOT NULL     (real schema NOT NULL — unused by query but must be supplied on INSERT)
--
-- Seed shape drives every connector assertion:
--   * supplier_code filter (SC-A-2025 vs SC-B-2025 isolation)
--   * sent_at EXTRACT(YEAR) filter (2024 row excluded from 2025 query)
--   * suspicious_only gate (default True excludes amounts <= 20_000_000)
--   * ORDER BY total_amount_clp DESC
--   * LIMIT respected

CREATE TABLE purchase_orders (
    order_id          BIGINT         PRIMARY KEY,
    order_code        TEXT,
    supplier_code     TEXT           NOT NULL,
    supplier_name     TEXT,
    total_amount_clp  NUMERIC(22, 2) NOT NULL,
    created_at        DATE,
    sent_at           DATE           NOT NULL,
    accepted_at       DATE,
    org_code          TEXT,
    org_name          TEXT,
    name              TEXT,
    order_type        TEXT           NOT NULL
);
CREATE INDEX ix_po_supplier_code ON purchase_orders (supplier_code);
CREATE INDEX ix_po_sent_at       ON purchase_orders (sent_at);

-- ---------------------------------------------------------------------------
-- Seed data — covers:
--   * SC-A-2025 with multiple orders in 2025 (some suspicious, some not)
--   * SC-A-2025 with a 2024 order to prove fiscal_year filter
--   * SC-B-2025 isolation — its orders never leak into an SC-A query
--   * Deterministic ORDER BY total_amount_clp DESC
-- ---------------------------------------------------------------------------

INSERT INTO purchase_orders
  (order_id, order_code, supplier_code, supplier_name, total_amount_clp,
   created_at, sent_at, accepted_at, org_code, org_name, name, order_type)
VALUES
  -- SC-A-2025 — 2025 orders, mix of suspicious + small.
  (1001, 'OC-2025-0001', 'SC-A-2025', 'ACME SA',  80000000.00,
   '2025-01-05', '2025-01-10', '2025-01-15', 'M-001', 'Ministerio A', 'Compra grande',      'SE'),
  (1002, 'OC-2025-0002', 'SC-A-2025', 'ACME SA',  50000000.00,
   '2025-03-05', '2025-03-10', '2025-03-15', 'M-001', 'Ministerio A', 'Compra mediana',     'SE'),
  (1003, 'OC-2025-0003', 'SC-A-2025', 'ACME SA',  30000000.00,
   '2025-05-05', '2025-05-10', '2025-05-15', 'M-001', 'Ministerio A', 'Compra chica',       'SE'),
  -- Below SUSPICIOUS_AMOUNT_MIN_CLP (20_000_000) — hidden by default.
  (1004, 'OC-2025-0004', 'SC-A-2025', 'ACME SA',   5000000.00,
   '2025-07-05', '2025-07-10', '2025-07-15', 'M-001', 'Ministerio A', 'Compra pequeña',     'SE'),
  (1005, 'OC-2025-0005', 'SC-A-2025', 'ACME SA',   1000000.00,
   '2025-09-05', '2025-09-10', '2025-09-15', 'M-001', 'Ministerio A', 'Micro compra',       'SE'),

  -- SC-A-2025 — 2024 order (must not show up in a fiscal_year=2025 query).
  (1100, 'OC-2024-0100', 'SC-A-2025', 'ACME SA', 400000000.00,
   '2024-06-05', '2024-06-10', '2024-06-15', 'M-001', 'Ministerio A', 'Compra historial',   'SE'),

  -- SC-B-2025 — Provider B orders, must never leak into an SC-A query.
  (2001, 'OC-2025-2001', 'SC-B-2025', 'BETA SPA', 70000000.00,
   '2025-02-05', '2025-02-10', '2025-02-15', 'M-002', 'Ministerio B', 'Otra compra grande', 'SE'),
  (2002, 'OC-2025-2002', 'SC-B-2025', 'BETA SPA', 25000000.00,
   '2025-04-05', '2025-04-10', '2025-04-15', 'M-002', 'Ministerio B', 'Otra compra',        'SE');
