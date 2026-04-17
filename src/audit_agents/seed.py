"""Synthetic provider seeder used by `audit-agents seed-fixtures`.

The smoke test needs the three upstream DBs populated with enough
synthetic-but-realistic data to drive a full enqueue/drain cycle
without hitting any real government API. This module generates that
payload deterministically so re-running `just smoke` produces the
same fixtures.

Layout:

  * `synthetic_provider_ruts(n)` returns `["10000001-K", "10000002-K", ...]`
    with valid Chilean mod-11 DVs. Deterministic; the i-th call with
    the same n returns the same list.
  * `seed_chilecompra(pool, ruts, *, year)` inserts 3-10
    purchase_orders per supplier plus corresponding items + one
    tender per supplier. Returns the total number of NEWLY inserted
    rows across all tables in that DB.
  * `seed_ministries(pool, ruts)` inserts 1-2 ubo_paths rows per
    supplier (beneficial_owner + shareholder for even-indexed suppliers).
  * `seed_dipres(pool, ruts, *, year)` inserts the matching
    purchase_orders shadow and 1 cartera transfer per supplier.

Every write uses `ON CONFLICT DO NOTHING` on primary keys so a re-seed does
not duplicate rows.
"""

from __future__ import annotations

from datetime import date, timedelta

import asyncpg


def _chilean_dv(rut_body: int) -> str:
    """Return the mod-11 verification digit for a Chilean RUT body.

    Algorithm: multiply digits right-to-left by a cycling 2-7 factor
    series, sum, compute `11 - (sum % 11)`; map 11 → "0", 10 → "K".
    Matches the canonical SII DV formula used throughout the codebase.
    """
    total = 0
    factor = 2
    body = rut_body
    while body > 0:
        total += (body % 10) * factor
        body //= 10
        factor = 2 if factor == 7 else factor + 1
    remainder = 11 - (total % 11)
    if remainder == 11:
        return "0"
    if remainder == 10:
        return "K"
    return str(remainder)


def synthetic_provider_ruts(n: int) -> list[str]:
    """Generate `n` deterministic provider RUTs starting at 10000001-<DV>."""
    out: list[str] = []
    base = 10_000_001
    for i in range(n):
        body = base + i
        out.append(f"{body}-{_chilean_dv(body)}")
    return out


async def seed_chilecompra(pool: asyncpg.Pool, ruts: list[str], *, year: int) -> int:
    """Insert synthetic purchase_orders + items + tenders per supplier.

    Each supplier gets 3 purchase_orders with realistic-looking amounts
    (one of them marked as a price anomaly via a large outlier). The
    harness's downstream price-anomaly detector depends on at least
    one outlier being present for the top-N drain to surface anything.

    Returns the sum of newly inserted rows across the three tables so
    the CLI can print a useful count.
    """
    inserted = 0
    async with pool.acquire() as conn, conn.transaction():
        for idx, rut in enumerate(ruts):
            supplier_name = f"Synthetic Proveedor {idx + 1} SpA"
            buyer_rut = f"601{(idx % 5) + 1:05d}-0"
            buyer_name = f"Ministerio Sintetico {(idx % 5) + 1}"
            # 3 orders per supplier — amounts: baseline, mid, outlier.
            base_amount = 5_000_000 + idx * 1_000_000
            amounts = [base_amount, base_amount * 2, base_amount * 10]
            for order_ix, amount in enumerate(amounts):
                order_id = f"SYN-{year}-{idx + 1:04d}-{order_ix + 1:02d}"
                result = await conn.execute(
                    """
                    INSERT INTO purchase_orders
                        (id, supplier_rut, supplier_name, buyer_rut, buyer_name,
                         amount_clp, fiscal_year)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    order_id,
                    rut,
                    supplier_name,
                    buyer_rut,
                    buyer_name,
                    amount,
                    year,
                )
                if result.endswith("1"):
                    inserted += 1
                # One item per order.
                await conn.execute(
                    """
                    INSERT INTO purchase_order_items
                        (purchase_order_id, description, amount_clp, category)
                    VALUES ($1, $2, $3, $4)
                    """,
                    order_id,
                    f"Item sintetico {order_ix + 1}",
                    amount,
                    "services" if order_ix % 2 == 0 else "goods",
                )
                inserted += 1

            # One tender awarded to this supplier.
            tender_id = f"SYN-LIC-{year}-{idx + 1:04d}"
            result = await conn.execute(
                """
                INSERT INTO tenders
                    (id, buyer_rut, title, fiscal_year, awarded_to_rut,
                     awarded_amount_clp)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (id) DO NOTHING
                """,
                tender_id,
                buyer_rut,
                f"Licitacion sintetica {idx + 1}",
                year,
                rut,
                amounts[1],
            )
            if result.endswith("1"):
                inserted += 1
    return inserted


async def seed_ministries(pool: asyncpg.Pool, ruts: list[str]) -> int:
    """Insert 1-2 synthetic ubo_paths per supplier.

    Even-indexed suppliers get an extra minority-shareholder row so
    the UBO researcher agent has a non-trivial chain to summarise in
    at least half of the cases.
    """
    inserted = 0
    async with pool.acquire() as conn, conn.transaction():
        for idx, rut in enumerate(ruts):
            # Primary beneficial owner (100%).
            owner_rut = f"{15_000_001 + idx}-{_chilean_dv(15_000_001 + idx)}"
            result = await conn.execute(
                """
                INSERT INTO ubo_paths
                    (supplier_rut, owner_rut, owner_name, role, ownership_pct,
                     hops, path_description)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (supplier_rut, owner_rut, role) DO NOTHING
                """,
                rut,
                owner_rut,
                f"Synthetic Owner {idx + 1}",
                "beneficial_owner",
                100.00 if idx % 2 == 1 else 60.00,
                1,
                f"{rut} -> {owner_rut}",
            )
            if result.endswith("1"):
                inserted += 1
            # Even-indexed: add a 40% shareholder.
            if idx % 2 == 0:
                share_rut = f"{15_100_001 + idx}-{_chilean_dv(15_100_001 + idx)}"
                result = await conn.execute(
                    """
                    INSERT INTO ubo_paths
                        (supplier_rut, owner_rut, owner_name, role, ownership_pct,
                         hops, path_description)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (supplier_rut, owner_rut, role) DO NOTHING
                    """,
                    rut,
                    share_rut,
                    f"Synthetic Holding {idx + 1}",
                    "shareholder",
                    40.00,
                    1,
                    f"{rut} -> {share_rut}",
                )
                if result.endswith("1"):
                    inserted += 1
    return inserted


async def seed_dipres(pool: asyncpg.Pool, ruts: list[str], *, year: int) -> int:
    """Insert shadow purchase_orders + 1 matching cartera transfer per supplier."""
    inserted = 0
    async with pool.acquire() as conn, conn.transaction():
        for idx, rut in enumerate(ruts):
            base_amount = 5_000_000 + idx * 1_000_000
            # Shadow PO row (primary key matches chilecompra's OC id).
            order_id = f"SYN-{year}-{idx + 1:04d}-01"
            result = await conn.execute(
                """
                INSERT INTO purchase_orders (id, supplier_rut, fiscal_year)
                VALUES ($1, $2, $3)
                ON CONFLICT (id) DO NOTHING
                """,
                order_id,
                rut,
                year,
            )
            if result.endswith("1"):
                inserted += 1
            # One cartera transfer (counterpart = supplier RUT — no mismatch).
            doc_id = f"SYN-DEV-{year}-{idx + 1:04d}"
            transfer_day = date(year, 3, 1) + timedelta(days=idx % 28)
            result = await conn.execute(
                """
                INSERT INTO cartera
                    (document_id, purchase_order_id, counterpart_rut,
                     amount_clp, transfer_date, cartera_source, fiscal_year)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (document_id) DO NOTHING
                """,
                doc_id,
                order_id,
                rut,
                base_amount,
                transfer_day,
                "devengos",
                year,
            )
            if result.endswith("1"):
                inserted += 1
    return inserted


__all__ = [
    "seed_chilecompra",
    "seed_dipres",
    "seed_ministries",
    "synthetic_provider_ruts",
]
