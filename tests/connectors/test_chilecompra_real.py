"""Chilecompra real-schema connector tests.

Exercises ``ChilecompraRepo.get_provider_orders_real`` — the real-schema
adapter that reads ``chilecompra.purchase_orders`` keyed by
``supplier_code`` (NOT ``supplier_rut`` — the real table has no RUT
column). RUT resolution is owned by ``MinistriesRepo.resolve_supplier_code``
and is NOT the chilecompra connector's responsibility.

The method filters by ``sent_at`` year (via ``EXTRACT(YEAR FROM sent_at)``),
applies a suspicious-amount gate by default, sorts by
``total_amount_clp DESC`` for deterministic LLM-prompt truncation, and
returns ``RealOrder`` rows with ``amount_clp`` aliased from the
upstream ``total_amount_clp`` column.

"""

from __future__ import annotations

from decimal import Decimal

import pytest

from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.real_types import RealOrder
from audit_agents.pipeline.prompt_discipline import SUSPICIOUS_AMOUNT_MIN_CLP

pytestmark = pytest.mark.asyncio


async def test_get_provider_orders_real_filters_by_supplier_code(
    chilecompra_real_dsn: str,
) -> None:
    """Query for SC-A-2025 returns only SC-A-2025 rows — never B's.

    Seed has orders for both SC-A-2025 and SC-B-2025 in 2025. The
    supplier_code filter must keep them isolated.
    """
    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        rows_a = await repo.get_provider_orders_real(
            "SC-A-2025", fiscal_year=2025, suspicious_only=False
        )
        rows_b = await repo.get_provider_orders_real(
            "SC-B-2025", fiscal_year=2025, suspicious_only=False
        )
    finally:
        await repo.close()

    assert all(r.supplier_code == "SC-A-2025" for r in rows_a)
    assert all(r.supplier_code == "SC-B-2025" for r in rows_b)
    # SC-A-2025 seed has 5 rows in 2025 (before suspicious filter).
    assert len(rows_a) == 5
    # SC-B-2025 seed has 2 rows in 2025.
    assert len(rows_b) == 2


async def test_get_provider_orders_real_filters_by_fiscal_year(
    chilecompra_real_dsn: str,
) -> None:
    """sent_at year filter excludes the 2024 order for SC-A-2025.

    Seed row 1100 (``OC-2024-0100``) has supplier_code=SC-A-2025 but
    sent_at in 2024 — it must NOT surface when fiscal_year=2025.
    Conversely, querying fiscal_year=2024 returns exactly that one row.
    """
    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        rows_2025 = await repo.get_provider_orders_real(
            "SC-A-2025", fiscal_year=2025, suspicious_only=False
        )
        rows_2024 = await repo.get_provider_orders_real(
            "SC-A-2025", fiscal_year=2024, suspicious_only=False
        )
    finally:
        await repo.close()

    order_codes_2025 = {r.order_code for r in rows_2025}
    assert "OC-2024-0100" not in order_codes_2025
    assert len(rows_2024) == 1
    assert rows_2024[0].order_code == "OC-2024-0100"


async def test_get_provider_orders_real_order_by_amount_desc(
    chilecompra_real_dsn: str,
) -> None:
    """Rows arrive sorted by total_amount_clp DESC (deterministic)."""
    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_provider_orders_real(
            "SC-A-2025", fiscal_year=2025, suspicious_only=False
        )
    finally:
        await repo.close()

    amounts = [r.amount_clp for r in rows]
    assert amounts == sorted(amounts, reverse=True)
    # Top row is 80M in the seed (row 1001).
    assert rows[0].amount_clp == Decimal("80000000.00")
    assert rows[0].order_code == "OC-2025-0001"


async def test_get_provider_orders_real_limit(
    chilecompra_real_dsn: str,
) -> None:
    """limit=2 respects the cap; LIMIT applies after ORDER BY so we get top-2."""
    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_provider_orders_real(
            "SC-A-2025", fiscal_year=2025, limit=2, suspicious_only=False
        )
    finally:
        await repo.close()

    assert len(rows) == 2
    # Top two amounts are 80M and 50M.
    assert rows[0].amount_clp == Decimal("80000000.00")
    assert rows[1].amount_clp == Decimal("50000000.00")


async def test_get_provider_orders_real_suspicious_only_filters_small_amounts(
    chilecompra_real_dsn: str,
) -> None:
    """Default suspicious_only=True drops rows at/below SUSPICIOUS_AMOUNT_MIN_CLP.

    Seed rows 1004 (5M) + 1005 (1M) for SC-A-2025 sit below the 20M
    threshold. With the default gate they must be excluded.
    """
    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_provider_orders_real("SC-A-2025", fiscal_year=2025)
    finally:
        await repo.close()

    # Only rows with amount > 20M remain — 80M, 50M, 30M = 3 rows.
    assert len(rows) == 3
    assert all(r.amount_clp > Decimal(SUSPICIOUS_AMOUNT_MIN_CLP) for r in rows)


async def test_get_provider_orders_real_suspicious_only_false_returns_all(
    chilecompra_real_dsn: str,
) -> None:
    """suspicious_only=False surfaces every matching row regardless of amount."""
    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_provider_orders_real(
            "SC-A-2025", fiscal_year=2025, suspicious_only=False
        )
    finally:
        await repo.close()

    # SC-A-2025 seed has 5 rows in 2025 (including the two <20M rows).
    assert len(rows) == 5
    amounts = {r.amount_clp for r in rows}
    assert Decimal("1000000.00") in amounts
    assert Decimal("5000000.00") in amounts


async def test_get_provider_orders_real_returns_empty_for_unknown_supplier(
    chilecompra_real_dsn: str,
) -> None:
    """Unknown supplier_code -> empty list (not an error)."""
    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_provider_orders_real(
            "SC-DOES-NOT-EXIST", fiscal_year=2025, suspicious_only=False
        )
    finally:
        await repo.close()

    assert rows == []


async def test_get_provider_orders_real_returns_real_order_shape(
    chilecompra_real_dsn: str,
) -> None:
    """Row validates as RealOrder; amount_clp aliased from total_amount_clp."""
    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_provider_orders_real(
            "SC-A-2025", fiscal_year=2025, limit=1, suspicious_only=False
        )
    finally:
        await repo.close()

    assert len(rows) == 1
    assert isinstance(rows[0], RealOrder)
    assert rows[0].supplier_code == "SC-A-2025"
    # amount_clp is the aliased field — upstream column is total_amount_clp.
    assert rows[0].amount_clp == Decimal("80000000.00")
    assert rows[0].order_code == "OC-2025-0001"
    assert rows[0].org_code == "M-001"
    assert rows[0].name == "Compra grande"
