-- tests/fixtures/schema/dipres.sql
--
-- Minimal DIPRES DDL. Simulates the four cartera tables plus the
-- dipres_supplier_aliases allow-list. We collapse the four
-- cartera shards into a single `cartera` table; the connector method
-- queries via a UNION ALL-style abstraction, so a single relation is
-- sufficient for the shape tests. A parallel `purchase_orders` shadow
-- is needed so `get_transfer_mismatches` can join supplier → OC → cartera
-- (self-RUT exemption).

CREATE TABLE cartera (
    document_id      TEXT        PRIMARY KEY,
    purchase_order_id TEXT,
    counterpart_rut  TEXT        NOT NULL,
    amount_clp       BIGINT      NOT NULL,
    transfer_date    DATE        NOT NULL,
    cartera_source   TEXT        NOT NULL CHECK (cartera_source IN ('compromisos','devengos','contable','bancaria')),
    fiscal_year      INT         NOT NULL
);
CREATE INDEX ix_cartera_counterpart_year ON cartera (counterpart_rut, fiscal_year);

-- Shadow purchase_orders (only the columns the mismatch SQL joins use).
CREATE TABLE purchase_orders (
    id           TEXT PRIMARY KEY,
    supplier_rut TEXT NOT NULL,
    fiscal_year  INT  NOT NULL
);

CREATE TABLE dipres_supplier_aliases (
    canonical_rut           TEXT NOT NULL,
    allowed_counterpart_rut TEXT NOT NULL,
    source                  TEXT NOT NULL,
    confidence              NUMERIC(3,2) NOT NULL DEFAULT 1.00,
    PRIMARY KEY (canonical_rut, allowed_counterpart_rut)
);

-- Synthetic data: 3 suppliers.
-- - Supplier 11: 2025 OC paid to himself (no mismatch)
-- - Supplier 22: 2025 OC paid to an unallowed alias (mismatch)
-- - Supplier 33: 2025 OC paid to an allowed alias (no mismatch)
INSERT INTO purchase_orders (id, supplier_rut, fiscal_year) VALUES
    ('OC-2025-0001', '11111111-1', 2025),
    ('OC-2025-0002', '22222222-2', 2025),
    ('OC-2025-0003', '33333333-3', 2025),
    ('OC-2024-0099', '11111111-1', 2024);

INSERT INTO cartera (document_id, purchase_order_id, counterpart_rut, amount_clp, transfer_date, cartera_source, fiscal_year) VALUES
    ('DEV-2025-0001', 'OC-2025-0001', '11111111-1',  5000000, '2025-03-01', 'devengos',    2025),
    ('DEV-2025-0002', 'OC-2025-0002', '70000001-1', 20000000, '2025-03-15', 'devengos',    2025),
    ('CMP-2025-0003', 'OC-2025-0003', '80000002-2', 40000000, '2025-04-10', 'compromisos', 2025),
    ('DEV-2024-0099', 'OC-2024-0099', '11111111-1',  9000000, '2024-10-01', 'devengos',    2024);

INSERT INTO dipres_supplier_aliases (canonical_rut, allowed_counterpart_rut, source, confidence) VALUES
    ('33333333-3', '80000002-2', 'human_review', 1.00);
