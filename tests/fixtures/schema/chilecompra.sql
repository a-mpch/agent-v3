-- tests/fixtures/schema/chilecompra.sql
--
-- Minimal Chilecompra DDL for connector tests. Column names
-- match the queried tables (`purchase_orders`, `purchase_order_items`,
-- `tenders`, `tender_offers`). Types are pragmatic — just enough to
-- drive `ChilecompraRepo.{list_top_providers, get_provider_orders,
-- get_provider_tenders}` in isolation. The production upstream schema
-- is far richer; the harness treats it as read-only anyway (I4).

CREATE TABLE purchase_orders (
    id             TEXT        PRIMARY KEY,
    supplier_rut   TEXT        NOT NULL,
    supplier_name  TEXT        NOT NULL,
    buyer_rut      TEXT        NOT NULL,
    buyer_name     TEXT        NOT NULL,
    amount_clp     BIGINT      NOT NULL,
    fiscal_year    INT         NOT NULL,
    issued_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_po_supplier_year ON purchase_orders (supplier_rut, fiscal_year);
CREATE INDEX ix_po_year_amount   ON purchase_orders (fiscal_year, amount_clp DESC);

CREATE TABLE purchase_order_items (
    id               BIGSERIAL  PRIMARY KEY,
    purchase_order_id TEXT      NOT NULL REFERENCES purchase_orders(id),
    description      TEXT       NOT NULL,
    amount_clp       BIGINT     NOT NULL,
    category         TEXT
);

CREATE TABLE tenders (
    id             TEXT        PRIMARY KEY,
    buyer_rut      TEXT        NOT NULL,
    title          TEXT        NOT NULL,
    fiscal_year    INT         NOT NULL,
    awarded_to_rut TEXT,
    awarded_amount_clp BIGINT
);

CREATE TABLE tender_offers (
    id          BIGSERIAL PRIMARY KEY,
    tender_id   TEXT      NOT NULL REFERENCES tenders(id),
    bidder_rut  TEXT      NOT NULL,
    amount_clp  BIGINT    NOT NULL,
    is_winner   BOOLEAN   NOT NULL DEFAULT false
);

-- 3 synthetic suppliers per the spec fixture family (11-/22-/33-). Amounts
-- chosen so list_top_providers(year=2025, top_n=3) returns 33 > 22 > 11.
INSERT INTO purchase_orders (id, supplier_rut, supplier_name, buyer_rut, buyer_name, amount_clp, fiscal_year) VALUES
    ('OC-2025-0001', '11111111-1', 'Proveedor Uno SpA',   '60100000-0', 'Ministerio A',  5000000,   2025),
    ('OC-2025-0002', '22222222-2', 'Proveedor Dos Ltda',  '60100000-0', 'Ministerio A', 20000000,   2025),
    ('OC-2025-0003', '33333333-3', 'Proveedor Tres SA',   '60200000-0', 'Ministerio B', 40000000,   2025),
    ('OC-2025-0004', '33333333-3', 'Proveedor Tres SA',   '60200000-0', 'Ministerio B', 10000000,   2025),
    ('OC-2024-0099', '11111111-1', 'Proveedor Uno SpA',   '60100000-0', 'Ministerio A',  9000000,   2024);

INSERT INTO purchase_order_items (purchase_order_id, description, amount_clp, category) VALUES
    ('OC-2025-0001', 'Item para proveedor uno',  5000000, 'services'),
    ('OC-2025-0002', 'Item para proveedor dos', 20000000, 'goods'),
    ('OC-2025-0003', 'Item A para proveedor tres', 25000000, 'services'),
    ('OC-2025-0003', 'Item B para proveedor tres', 15000000, 'services'),
    ('OC-2025-0004', 'Item para proveedor tres v2', 10000000, 'goods');

INSERT INTO tenders (id, buyer_rut, title, fiscal_year, awarded_to_rut, awarded_amount_clp) VALUES
    ('LIC-2025-AA', '60100000-0', 'Licitacion servicios TI', 2025, '22222222-2', 20000000),
    ('LIC-2025-BB', '60200000-0', 'Licitacion obra menor',   2025, '33333333-3', 40000000);

INSERT INTO tender_offers (tender_id, bidder_rut, amount_clp, is_winner) VALUES
    ('LIC-2025-AA', '11111111-1', 22000000, false),
    ('LIC-2025-AA', '22222222-2', 20000000, true),
    ('LIC-2025-BB', '33333333-3', 40000000, true);
