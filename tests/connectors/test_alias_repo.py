"""Regression coverage for `AliasRepo` + split-DSN DIPRES mismatch path.

Pre-fix: `DipresRepo.get_transfer_mismatches` joined cartera
(DIPRES container) + purchase_orders (chilecompra container) +
dipres_supplier_aliases (app DB container) in a single SQL on the
DIPRES DSN. That only worked in a single-DB test fixture; production
put each table on its own container and the join raised
`UndefinedTableError`.

Post-fix: the DIPRES connector owns ONLY cartera; the alias lookups
live in a separate `AliasRepo` (app DB pool); the DIPRES agent tool
assembles the cross-DB view in Python.

This test exercises the split-DSN path with:

  * DIPRES DSN → `DipresRepo` (cartera only)
  * App DB DSN (here the Janitor-managed audit_agents_app_test DB) →
    `AliasRepo` (dipres_supplier_aliases)

and asserts the filter matches the alias semantics without
any cross-container SQL.
"""

from __future__ import annotations

import asyncpg

from audit_agents.connectors.alias_repo import AliasRepo
from audit_agents.connectors.dipres import DipresRepo


async def test_alias_repo_reads_app_db_allow_list(app_dsn: str) -> None:
    """`AliasRepo.is_allowed_alias` / `allowed_counterparts` hit the app DB.

    Uses `app_dsn` — the Janitor-managed app DB — not the DIPRES DSN.
    Pre-fix, reaching the alias table required a cross-container join
    on the DIPRES DSN; post-fix it's a direct app-pool query.
    """
    pool = await asyncpg.create_pool(dsn=app_dsn)
    try:
        # The conftest's `seeded_app_db` applies 001_dipres_supplier_aliases,
        # but NOT by default — this test suite only sees the Phase-7 slice.
        # Apply 001 + seed inline so we're self-contained.
        async with pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dipres_supplier_aliases (
                    canonical_rut           TEXT         NOT NULL,
                    allowed_counterpart_rut TEXT         NOT NULL,
                    source                  TEXT         NOT NULL,
                    confidence              NUMERIC(3,2) NOT NULL DEFAULT 1.00,
                    notes                   TEXT,
                    created_at              TIMESTAMPTZ  NOT NULL DEFAULT now(),
                    PRIMARY KEY (canonical_rut, allowed_counterpart_rut)
                )
                """,
            )
            await conn.execute(
                "INSERT INTO dipres_supplier_aliases "
                "(canonical_rut, allowed_counterpart_rut, source) VALUES "
                "($1, $2, 'human_review')",
                "33333333-3",
                "80000002-2",
            )

        alias_repo = AliasRepo(pool)
        # Whitelisted pair → True.
        assert (await alias_repo.is_allowed_alias("33333333-3", "80000002-2")) is True
        # Unknown pair → False.
        assert (await alias_repo.is_allowed_alias("33333333-3", "99999999-9")) is False
        # Batch lookup — set shape.
        whitelist = await alias_repo.allowed_counterparts("33333333-3")
        assert whitelist == {"80000002-2"}
        empty = await alias_repo.allowed_counterparts("00000000-0")
        assert empty == set()
    finally:
        await pool.close()


async def test_dipres_mismatch_split_dsn_path(
    dipres_dsn: str,
    app_dsn: str,
) -> None:
    """End-to-end split-DSN filter: DIPRES pool + AliasRepo pool.

    Mirrors what the production tool does: two physically-separate
    pools, result assembled in Python, matching the alias
    semantics even though no SQL joins the two tables.
    """
    dipres_repo = DipresRepo(dsn=dipres_dsn)
    await dipres_repo.connect()
    app_pool = await asyncpg.create_pool(dsn=app_dsn)
    try:
        async with app_pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dipres_supplier_aliases (
                    canonical_rut           TEXT         NOT NULL,
                    allowed_counterpart_rut TEXT         NOT NULL,
                    source                  TEXT         NOT NULL,
                    confidence              NUMERIC(3,2) NOT NULL DEFAULT 1.00,
                    notes                   TEXT,
                    created_at              TIMESTAMPTZ  NOT NULL DEFAULT now(),
                    PRIMARY KEY (canonical_rut, allowed_counterpart_rut)
                )
                """,
            )
            # 33 → 80 is whitelisted; 22 has no whitelist rows.
            await conn.execute(
                "INSERT INTO dipres_supplier_aliases "
                "(canonical_rut, allowed_counterpart_rut, source) VALUES "
                "($1, $2, 'human_review')",
                "33333333-3",
                "80000002-2",
            )
        alias_repo = AliasRepo(app_pool)

        # Supplier 22 → cartera row paid to 70000001-1, not whitelisted →
        # mismatch.
        raw_22 = await dipres_repo.get_transfer_mismatches(
            ["OC-2025-0002"], 2025, supplier_rut="22222222-2"
        )
        whitelist_22 = await alias_repo.allowed_counterparts("22222222-2")
        mismatches_22 = [
            r
            for r in raw_22
            if r.actual_counterpart_rut != "22222222-2"
            and r.actual_counterpart_rut not in whitelist_22
        ]
        assert len(mismatches_22) == 1
        assert mismatches_22[0].actual_counterpart_rut == "70000001-1"

        # Supplier 33 → cartera row paid to 80000002-2, whitelisted → filter
        # drops it.
        raw_33 = await dipres_repo.get_transfer_mismatches(
            ["OC-2025-0003"], 2025, supplier_rut="33333333-3"
        )
        whitelist_33 = await alias_repo.allowed_counterparts("33333333-3")
        mismatches_33 = [
            r
            for r in raw_33
            if r.actual_counterpart_rut != "33333333-3"
            and r.actual_counterpart_rut not in whitelist_33
        ]
        assert mismatches_33 == [], (
            f"33's whitelist must suppress 80000002-2; got {mismatches_33!r}"
        )
    finally:
        await dipres_repo.close()
        await app_pool.close()
