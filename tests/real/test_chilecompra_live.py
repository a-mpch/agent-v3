"""Real-data acceptance tests for :class:`ChilecompraRepo`.

Exercises ``get_provider_orders_real`` against a live ``chilecompra`` DB.
Orders are keyed by ``supplier_code`` (not RUT) in
the real schema, so every test either uses a pre-known supplier_code
or resolves one through :class:`MinistriesRepo` first (mirroring the
production flow).

Gated by ``AUDIT_AGENTS_REAL_TEST=1`` at the conftest level.
"""

from __future__ import annotations

import os
from decimal import Decimal

import pytest

from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.ministries import MinistriesRepo
from audit_agents.connectors.real_types import RealOrder

pytestmark = [pytest.mark.asyncio, pytest.mark.real_data]


async def _top_supplier_code_for_year(year: int) -> str | None:
    """Resolve the supplier_code of the highest-spend 2025 provider.

    Helper: walks down the top-N list until one resolves to a non-null
    supplier_code. Returns ``None`` if nobody in the top-20 has a code
    (shouldn't happen in practice but the test is explicit about it).
    """
    min_repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    await min_repo.connect()
    try:
        top = await min_repo.list_providers_real(period_year=year, top_n=20)
        for p in top:
            code = await min_repo.resolve_supplier_code(p.supplier_rut, period_year=year)
            if code:
                return code
        return None
    finally:
        await min_repo.close()


async def test_get_provider_orders_real_returns_nonempty_for_top_supplier() -> None:
    """For a top-spending supplier, 2025 returns at least 1 order.

    With ``suspicious_only=True`` the amount gate could theoretically
    filter to zero; if that happens we retry with ``suspicious_only=False``
    so the assertion is about reachability, not heuristic tuning.
    """
    code = await _top_supplier_code_for_year(2025)
    if code is None:
        pytest.skip("no top-20 provider has a resolvable supplier_code for 2025")

    repo = ChilecompraRepo(dsn=os.environ["CHILECOMPRA_DSN"])
    await repo.connect()
    try:
        rows = await repo.get_provider_orders_real(
            code, fiscal_year=2025, suspicious_only=True, limit=10
        )
        if not rows:
            rows = await repo.get_provider_orders_real(
                code, fiscal_year=2025, suspicious_only=False, limit=10
            )
    finally:
        await repo.close()

    assert rows, (
        f"supplier_code={code!r} returned no 2025 orders even with "
        "suspicious_only=False — unexpected for a top-20 supplier"
    )
    assert all(isinstance(r, RealOrder) for r in rows)
    assert all(r.supplier_code == code for r in rows), (
        "supplier_code filter leaked rows from a different supplier"
    )


async def test_get_provider_orders_real_amounts_are_decimal() -> None:
    """``amount_clp`` on every row is a ``Decimal`` (pydantic coerced)."""
    code = await _top_supplier_code_for_year(2025)
    if code is None:
        pytest.skip("no top-20 provider has a resolvable supplier_code for 2025")

    repo = ChilecompraRepo(dsn=os.environ["CHILECOMPRA_DSN"])
    await repo.connect()
    try:
        rows = await repo.get_provider_orders_real(
            code, fiscal_year=2025, suspicious_only=False, limit=5
        )
    finally:
        await repo.close()

    if not rows:
        pytest.skip(f"supplier_code={code!r} has no 2025 orders to inspect")

    for r in rows:
        assert isinstance(r.amount_clp, Decimal), (
            f"expected Decimal amount_clp, got {type(r.amount_clp).__name__}"
        )


async def test_get_provider_orders_real_filters_by_fiscal_year() -> None:
    """Year filter is effective — 2024 query never returns 2025 rows.

    The real ``purchase_orders`` table uses ``EXTRACT(YEAR FROM sent_at)``
    for the fiscal-year filter; this test proves the filter isn't a
    no-op by confirming that a 2024 query returns only rows whose
    ``sent_at`` is in calendar year 2024.
    """
    code = await _top_supplier_code_for_year(2025)
    if code is None:
        pytest.skip("no top-20 provider has a resolvable supplier_code for 2025")

    repo = ChilecompraRepo(dsn=os.environ["CHILECOMPRA_DSN"])
    await repo.connect()
    try:
        rows_2024 = await repo.get_provider_orders_real(
            code, fiscal_year=2024, suspicious_only=False, limit=20
        )
    finally:
        await repo.close()

    if not rows_2024:
        pytest.skip(f"supplier_code={code!r} has no 2024 rows to validate filter")

    for r in rows_2024:
        assert r.sent_at is not None, "fiscal_year filter should exclude rows with NULL sent_at"
        assert r.sent_at.year == 2024, (
            f"fiscal_year=2024 leaked a row with sent_at.year={r.sent_at.year}"
        )
