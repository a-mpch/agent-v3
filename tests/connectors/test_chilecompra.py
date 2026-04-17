"""Chilecompra connector tests."""

from __future__ import annotations

import asyncpg
import pytest

from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.errors import UpstreamWriteAttempted
from audit_agents.connectors.types import Order, Provider, Tender

pytestmark = pytest.mark.asyncio


async def test_list_top_providers_returns_ordered_rows(chilecompra_dsn: str) -> None:
    """3 seed suppliers; list_top_providers(2025, 3) returns them ordered by amount desc."""
    repo = ChilecompraRepo(dsn=chilecompra_dsn)
    await repo.connect()
    try:
        rows = await repo.list_top_providers(year=2025, top_n=3)
    finally:
        await repo.close()

    assert len(rows) == 3
    assert all(isinstance(r, Provider) for r in rows)
    # Fixture amounts: 33-* is 50M, 22-* is 20M, 11-* is 5M.
    ruts = [r.supplier_rut for r in rows]
    assert ruts == ["33333333-3", "22222222-2", "11111111-1"]
    # Amount monotonically decreasing.
    amounts = [r.total_amount_clp for r in rows]
    assert amounts == sorted(amounts, reverse=True)


async def test_get_provider_orders_filters_by_year(chilecompra_dsn: str) -> None:
    """Year=2025 returns only 2025 rows for supplier 11-*; the 2024 row is excluded.

    Pass ``suspicious_only=False`` because the fixture row
    for supplier 11-* is 5M CLP, below the production default 20M CLP
    suspicious-amount gate. Real-data callers accept the
    default; fixture tests that want to exercise year-filtering on
    low-amount synthetic rows opt out of the gate explicitly.
    """
    repo = ChilecompraRepo(dsn=chilecompra_dsn)
    await repo.connect()
    try:
        rows = await repo.get_provider_orders(
            supplier_rut="11111111-1", year=2025, suspicious_only=False
        )
    finally:
        await repo.close()

    assert len(rows) >= 1
    assert all(isinstance(r, Order) for r in rows)
    assert all(r.fiscal_year == 2025 for r in rows)
    assert all(r.supplier_rut == "11111111-1" for r in rows)


async def test_get_provider_tenders_shape(chilecompra_dsn: str) -> None:
    """Tenders model validates + returns the expected row for supplier 22-*."""
    repo = ChilecompraRepo(dsn=chilecompra_dsn)
    await repo.connect()
    try:
        rows = await repo.get_provider_tenders(supplier_rut="22222222-2", year=2025)
    finally:
        await repo.close()

    assert len(rows) >= 1
    assert all(isinstance(r, Tender) for r in rows)
    assert rows[0].tender_id == "LIC-2025-AA"


async def test_connection_is_read_only(chilecompra_dsn: str) -> None:
    """Write through the pool raises at the database layer."""
    repo = ChilecompraRepo(dsn=chilecompra_dsn)
    await repo.connect()
    try:
        # Acquire a raw connection and try to write — read-only role must reject.
        with pytest.raises((UpstreamWriteAttempted, asyncpg.PostgresError)):
            async with repo.acquire() as conn:
                await conn.execute(
                    "INSERT INTO purchase_orders "
                    "(id, supplier_rut, supplier_name, buyer_rut,"
                    " buyer_name, amount_clp, fiscal_year) "
                    "VALUES ('OC-HACK', '99999999-9', 'x', '60100000-0', 'x', 1, 2025)"
                )
    finally:
        await repo.close()
