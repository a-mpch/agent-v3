#!/usr/bin/env bash
# scripts/seed_fixtures.sh — one-shot Chilecompra fixture seed.
#
# Loads 10 synthetic providers (RUTs in the `11.111.111-1` family, SPEC §7.7
# fixture convention) into the chilecompra container so `audit-agents
# enqueue --year 2025 --top 10` has real top-N rows to pull. Safe to re-run;
# the INSERTs use ON CONFLICT DO NOTHING against a primary-key-constrained
# `purchase_orders` table.
#
# Prereqs: `just up` has the three Postgres containers running.

set -euo pipefail

docker compose exec -T chilecompra psql -U postgres -d chilecompra <<'SQL'
CREATE TABLE IF NOT EXISTS purchase_orders (
    id             TEXT        PRIMARY KEY,
    supplier_rut   TEXT        NOT NULL,
    supplier_name  TEXT        NOT NULL,
    buyer_rut      TEXT        NOT NULL,
    buyer_name     TEXT        NOT NULL,
    amount_clp     BIGINT      NOT NULL,
    fiscal_year    INT         NOT NULL,
    issued_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_po_supplier_year ON purchase_orders (supplier_rut, fiscal_year);

INSERT INTO purchase_orders
    (id, supplier_rut, supplier_name, buyer_rut, buyer_name, amount_clp, fiscal_year)
VALUES
    ('OC-2025-SEED-0001', '11111111-1', 'Proveedor Uno',  '60100000-0', 'Ministerio A', 100000000, 2025),
    ('OC-2025-SEED-0002', '22222222-2', 'Proveedor Dos',  '60100000-0', 'Ministerio A',  90000000, 2025),
    ('OC-2025-SEED-0003', '33333333-3', 'Proveedor Tres', '60200000-0', 'Ministerio B',  80000000, 2025),
    ('OC-2025-SEED-0004', '44444444-4', 'Proveedor Cuatro','60100000-0', 'Ministerio A',  70000000, 2025),
    ('OC-2025-SEED-0005', '55555555-5', 'Proveedor Cinco', '60200000-0', 'Ministerio B',  60000000, 2025),
    ('OC-2025-SEED-0006', '66666666-6', 'Proveedor Seis',  '60100000-0', 'Ministerio A',  50000000, 2025),
    ('OC-2025-SEED-0007', '77777777-7', 'Proveedor Siete', '60200000-0', 'Ministerio B',  40000000, 2025),
    ('OC-2025-SEED-0008', '88888888-8', 'Proveedor Ocho',  '60100000-0', 'Ministerio A',  30000000, 2025),
    ('OC-2025-SEED-0009', '99999999-9', 'Proveedor Nueve', '60200000-0', 'Ministerio B',  20000000, 2025),
    ('OC-2025-SEED-0010', '10000000-0', 'Proveedor Diez',  '60100000-0', 'Ministerio A',  10000000, 2025)
ON CONFLICT (id) DO NOTHING;
SQL

echo "Seeded 10 fixture providers into chilecompra.purchase_orders for fiscal_year 2025."
