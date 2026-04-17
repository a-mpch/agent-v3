-- tests/fixtures/schema/dipres_real.sql
--
-- Real-schema DDL mirroring the live-probed shape of
-- ``audit_2026.fact_og1_transfers`` and ``audit_2026.fact_og2_procurement``
-- (probe dated 2026-04-17). Used by connector tests for
-- ``DipresRepo.get_transfers_by_counterpart_real`` and
-- ``DipresRepo.get_procurement_by_supplier_real``.
--
-- Crucial architectural facts from the probe:
--
--   * ``fact_og1_transfers`` HAS ``receiving_entity_rut`` (TEXT) — a proper
--     counterpart identifier column. The transfer query filters on it
--     using ``IN ($dashed, $dashfree)`` so either storage format resolves.
--
--   * ``fact_og2_procurement`` has NO RUT column. Supplier identity is
--     only carried as ``payment_recipient_name`` (free-text, nullable).
--     Until DIPRES upstream adds a supplier_rut column (tracked as a
--     schema-upgrade request), the query falls back to a case-insensitive
--     substring match on the supplier name. This is documented on the
--     method itself; the tests explicitly exercise the name-match path.
--
--   * Both tables use ``anio TEXT`` (not ``fiscal_year INT``) for the
--     year dimension — the real loader stores the year as a string
--     because the upstream spreadsheets do. Queries cast ``$year::text``
--     before comparing; this test fixture follows the same shape.
--
--   * ``id`` is a UUID (``gen_random_uuid()`` default upstream). The
--     fixture emits fixed UUIDs so test assertions are deterministic.
--
-- Both tables live under the ``audit_2026`` schema upstream. The test
-- DB creates the schema + tables so queries can qualify the relation
-- name exactly as production SQL does.

CREATE SCHEMA IF NOT EXISTS audit_2026;

-- ---------------------------------------------------------------------------
-- fact_og1_transfers — transfer-type spend (convenios, transferencias).
-- Column list is the probe-observed subset the query reads, plus the
-- NOT NULL source_* columns that constrain INSERTs upstream (we supply
-- stable UUIDs on seed rows so the table definition matches production).
-- ---------------------------------------------------------------------------

CREATE TABLE audit_2026.fact_og1_transfers (
    id                          UUID           PRIMARY KEY DEFAULT gen_random_uuid(),
    agreement_id                TEXT           NOT NULL,
    agreement_type              TEXT,
    agreement_scope             TEXT,
    transfer_name               TEXT,
    transfer_purpose            TEXT,
    agreement_signing_date      DATE,
    start_date                  DATE,
    end_date                    DATE,
    validity_days               BIGINT,
    budget_classification       TEXT,
    receiving_entity_rut        TEXT,
    receiving_entity_name       TEXT,
    total_agreement_amount_clp  NUMERIC(20, 2),
    total_paid_amount_clp       NUMERIC(20, 2),
    anio                        TEXT,
    ministry                    TEXT,
    service                     TEXT,
    -- source_* NOT NULL mirrors production; fixtures populate them with
    -- fixed UUIDs so the constraints hold on INSERT.
    source_submission_id        UUID           NOT NULL,
    source_parse_snapshot_id    UUID           NOT NULL,
    source_staging_row_id       UUID           NOT NULL,
    source_sheet_name           TEXT           NOT NULL
);

CREATE INDEX ix_og1_receiving_entity_rut ON audit_2026.fact_og1_transfers (receiving_entity_rut);
CREATE INDEX ix_og1_anio                 ON audit_2026.fact_og1_transfers (anio);

-- ---------------------------------------------------------------------------
-- fact_og2_procurement — procurement-type spend (OCs, licitaciones).
-- No RUT column — fall back to payment_recipient_name substring match.
-- ---------------------------------------------------------------------------

CREATE TABLE audit_2026.fact_og2_procurement (
    id                          UUID           PRIMARY KEY DEFAULT gen_random_uuid(),
    purchase_id                 TEXT           NOT NULL,
    purchase_modality           TEXT,
    acquisition_name            TEXT,
    contracted_product_service  TEXT,
    purchase_purpose            TEXT,
    budget_classification       TEXT,
    award_resolution_number     TEXT,
    award_resolution_date       DATE,
    purchase_order_count        INTEGER,
    total_paid_amount           NUMERIC(20, 2),
    total_amount_clp            NUMERIC(20, 2),
    total_paid_amount_clp       NUMERIC(20, 2),
    award_date                  DATE,
    service_start_date          DATE,
    service_end_date            DATE,
    payment_recipient_name      TEXT,
    anio                        TEXT,
    ministry                    TEXT,
    service                     TEXT,
    -- Upstream NOT NULL columns.
    submission_id               UUID           NOT NULL,
    parse_snapshot_id           UUID           NOT NULL,
    sheet_name                  TEXT           NOT NULL DEFAULT 'OG 2 Contratación Pública',
    row_number                  INTEGER        NOT NULL,
    row_hash                    TEXT           NOT NULL
);

CREATE INDEX ix_og2_recipient_name ON audit_2026.fact_og2_procurement (payment_recipient_name);
CREATE INDEX ix_og2_anio           ON audit_2026.fact_og2_procurement (anio);

-- ---------------------------------------------------------------------------
-- Seed data.
--
-- fact_og1_transfers — 5 rows, deterministic UUIDs.
--
--   * 3 rows for counterpart 79690660-K (Provider A) in 2025 (one stored
--     dash-free to exercise the IN ($dashed, $dashfree) normalisation)
--   * 1 row for counterpart 79690660-K in 2024 (must be excluded by the
--     fiscal_year=2025 filter)
--   * 1 row for counterpart 76086428-5 (Provider B) in 2025 (isolation)
-- ---------------------------------------------------------------------------

INSERT INTO audit_2026.fact_og1_transfers (
    id, agreement_id, transfer_name, transfer_purpose,
    agreement_signing_date, start_date, end_date, validity_days,
    receiving_entity_rut, receiving_entity_name,
    total_agreement_amount_clp, total_paid_amount_clp,
    anio, ministry, service,
    source_submission_id, source_parse_snapshot_id, source_staging_row_id,
    source_sheet_name
) VALUES
  -- Provider A — 2025, dashed storage.
  ('11111111-1111-1111-1111-111111110001', 'AGR-2025-A1', 'Convenio A Grande', 'Transferencia pedagogica',
   '2025-01-05', '2025-01-10', '2025-12-31', 356,
   '79690660-K', 'ACME SA',
   60000000.00, 40000000.00,
   '2025', 'Ministerio A', 'Servicio A1',
   '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002',
   '00000000-0000-0000-0000-000000000003', 'OG 1'),

  -- Provider A — 2025, dashed storage (second row for deterministic ordering).
  ('11111111-1111-1111-1111-111111110002', 'AGR-2025-A2', 'Convenio A Mediano', 'Transferencia operativa',
   '2025-03-05', '2025-03-10', '2025-12-31', 296,
   '79690660-K', 'ACME SA',
   20000000.00, 10000000.00,
   '2025', 'Ministerio A', 'Servicio A1',
   '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002',
   '00000000-0000-0000-0000-000000000004', 'OG 1'),

  -- Provider A — 2025, DASH-FREE storage (exercises IN ($1, $2) tolerance).
  ('11111111-1111-1111-1111-111111110003', 'AGR-2025-A3', 'Convenio A Chico', 'Transferencia complementaria',
   '2025-06-05', '2025-06-10', '2025-12-31', 204,
   '79690660K', 'ACME SA',
   8000000.00, 5000000.00,
   '2025', 'Ministerio A', 'Servicio A1',
   '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002',
   '00000000-0000-0000-0000-000000000005', 'OG 1'),

  -- Provider A — 2024 (fiscal_year filter must exclude).
  ('11111111-1111-1111-1111-111111110004', 'AGR-2024-A4', 'Convenio A 2024', 'Transferencia historica',
   '2024-06-05', '2024-06-10', '2024-12-31', 209,
   '79690660-K', 'ACME SA',
   30000000.00, 30000000.00,
   '2024', 'Ministerio A', 'Servicio A1',
   '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002',
   '00000000-0000-0000-0000-000000000006', 'OG 1'),

  -- Provider B — 2025 (isolation).
  ('22222222-2222-2222-2222-222222220001', 'AGR-2025-B1', 'Convenio B', 'Transferencia B',
   '2025-02-05', '2025-02-10', '2025-12-31', 329,
   '76086428-5', 'BETA SPA',
   15000000.00, 8000000.00,
   '2025', 'Ministerio B', 'Servicio B1',
   '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002',
   '00000000-0000-0000-0000-000000000007', 'OG 1');

-- ---------------------------------------------------------------------------
-- fact_og2_procurement — 5 rows.
--
--   * 3 rows with payment_recipient_name containing 'ACME' in 2025
--   * 1 row with ACME in 2024 (fiscal_year filter must exclude)
--   * 1 row for a different supplier ('BETA SPA') in 2025 (isolation)
--
-- The name-match predicate is case-insensitive substring; the assertion
-- mirrors that shape.
-- ---------------------------------------------------------------------------

INSERT INTO audit_2026.fact_og2_procurement (
    id, purchase_id, acquisition_name, contracted_product_service,
    purchase_purpose, budget_classification,
    total_paid_amount, total_amount_clp, total_paid_amount_clp,
    award_date, service_start_date, service_end_date,
    payment_recipient_name,
    anio, ministry, service,
    submission_id, parse_snapshot_id, sheet_name, row_number, row_hash
) VALUES
  -- ACME 2025 row 1 — largest amount, stable top.
  ('33333333-3333-3333-3333-333333330001', 'OC-2025-P1', 'Adquisición grande', 'Servicios profesionales',
   'Licitación pública', '24-03-001',
   90000000.00, 100000000.00, 90000000.00,
   '2025-02-15', '2025-03-01', '2025-12-31',
   'ACME SA',
   '2025', 'Ministerio A', 'Servicio A1',
   '00000000-0000-0000-0000-0000000000a1', '00000000-0000-0000-0000-0000000000a2',
   'OG 2', 1, 'hash-p1'),

  -- ACME 2025 row 2 — case variant in the name ("ACME s.a.") to exercise
  -- ILIKE / case-insensitive match.
  ('33333333-3333-3333-3333-333333330002', 'OC-2025-P2', 'Adquisición mediana', 'Bienes',
   'Compra ágil', '24-03-001',
   25000000.00, 30000000.00, 25000000.00,
   '2025-04-15', '2025-05-01', '2025-11-30',
   'acme s.a.',
   '2025', 'Ministerio A', 'Servicio A1',
   '00000000-0000-0000-0000-0000000000a1', '00000000-0000-0000-0000-0000000000a2',
   'OG 2', 2, 'hash-p2'),

  -- ACME 2025 row 3 — smaller amount, still matches name.
  ('33333333-3333-3333-3333-333333330003', 'OC-2025-P3', 'Adquisición chica', 'Servicios',
   'Trato directo', '24-03-001',
   5000000.00, 5000000.00, 5000000.00,
   '2025-07-15', '2025-08-01', '2025-10-31',
   'ACME SA',
   '2025', 'Ministerio A', 'Servicio A1',
   '00000000-0000-0000-0000-0000000000a1', '00000000-0000-0000-0000-0000000000a2',
   'OG 2', 3, 'hash-p3'),

  -- ACME 2024 — fiscal_year filter must exclude.
  ('33333333-3333-3333-3333-333333330004', 'OC-2024-P4', 'Adquisición 2024', 'Bienes',
   'Licitación pública', '24-03-001',
   40000000.00, 40000000.00, 40000000.00,
   '2024-07-15', '2024-08-01', '2024-12-31',
   'ACME SA',
   '2024', 'Ministerio A', 'Servicio A1',
   '00000000-0000-0000-0000-0000000000a1', '00000000-0000-0000-0000-0000000000a2',
   'OG 2', 4, 'hash-p4'),

  -- Other supplier 2025 — isolation; must not leak into an ACME query.
  ('44444444-4444-4444-4444-444444440001', 'OC-2025-P5', 'Adquisición otra', 'Servicios',
   'Licitación pública', '24-03-001',
   50000000.00, 50000000.00, 50000000.00,
   '2025-03-15', '2025-04-01', '2025-12-31',
   'BETA SPA',
   '2025', 'Ministerio B', 'Servicio B1',
   '00000000-0000-0000-0000-0000000000a1', '00000000-0000-0000-0000-0000000000a2',
   'OG 2', 5, 'hash-p5');
