"""End-to-end cross-pool smoke test.

Exercises the seed-stage orchestration path through ALL three live
upstream DBs in one test:

    ministries.providers  (RUT -> supplier_code)
          |
          v
    chilecompra.purchase_orders  (supplier_code -> orders)
          |
          v
    assertion: every returned RealOrder carries supplier_code ==
               resolved_code (the ministries-side resolution was
               faithful through the chilecompra filter)

This is a read-only smoke, not a data-quality audit: we only assert
that the plumbing works end-to-end, not that the amounts / counts
make business sense.

Gated by ``AUDIT_AGENTS_REAL_TEST=1`` at the conftest level.
"""

from __future__ import annotations

import os

import pytest

from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.ministries import MinistriesRepo

pytestmark = [pytest.mark.asyncio, pytest.mark.real_data]


async def test_rut_to_supplier_code_to_orders_roundtrip() -> None:
    """Top-N -> resolve -> query orders: every row carries the resolved code.

    Walks the top-20 providers for 2025 until we find one whose
    supplier_code resolves AND whose chilecompra orders contain at
    least one row (with suspicious_only=False so we're not filtering).
    Then asserts every returned order has ``supplier_code ==
    resolved_code`` — the chain of filters is internally consistent.
    """
    min_repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    cc_repo = ChilecompraRepo(dsn=os.environ["CHILECOMPRA_DSN"])
    await min_repo.connect()
    await cc_repo.connect()
    try:
        top = await min_repo.list_providers_real(period_year=2025, top_n=20)
        if not top:
            pytest.skip("no providers for 2025 — cannot run end-to-end test")

        resolved_code: str | None = None
        orders = []
        for p in top:
            code = await min_repo.resolve_supplier_code(p.supplier_rut, period_year=2025)
            if not code:
                continue
            orders = await cc_repo.get_provider_orders_real(
                code, fiscal_year=2025, suspicious_only=False, limit=5
            )
            if orders:
                resolved_code = code
                break

        if resolved_code is None:
            pytest.skip(
                "no top-20 provider has both a resolvable supplier_code "
                "and at least one 2025 order — cannot assert roundtrip"
            )
    finally:
        await cc_repo.close()
        await min_repo.close()

    assert orders
    assert all(o.supplier_code == resolved_code for o in orders), (
        f"roundtrip broken: expected every order.supplier_code == {resolved_code!r}, "
        f"got {[o.supplier_code for o in orders]}"
    )
