"""Real-data acceptance tests for :class:`MinistriesRepo`.

These tests exercise the four real-schema methods
against a **live** ministries DB:

- ``list_providers_real``
- ``resolve_supplier_code``
- ``ubo_paths_real``
- ``provider_alerts_real``

They are NOT TDD-able — we cannot RED them without live data. They are
ACCEPTANCE tests: if they pass, the real-schema methods demonstrably
work end-to-end against the real data shape. The suite is gated by
``AUDIT_AGENTS_REAL_TEST=1`` at the conftest level, so ``just verify``
skips them by default.

Each test instantiates ``MinistriesRepo`` directly from
``MINISTRIES_DSN`` — we want to exercise the full connector surface
(including the pool setup, the read-only transaction, the JSON codec
registration, the RUT normalisation), not just raw asyncpg.
"""

from __future__ import annotations

import os
from decimal import Decimal
from itertools import pairwise

import pytest

from audit_agents.connectors.ministries import MinistriesRepo
from audit_agents.connectors.real_types import (
    RealOwnershipPath,
    RealProvider,
    RealProviderAlert,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.real_data]


# ---------------------------------------------------------------------------
# list_providers_real.
# ---------------------------------------------------------------------------


async def test_list_providers_real_returns_top_5_for_2025() -> None:
    """Top-5 providers for 2025 returns 5 rows with decreasing spend."""
    repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    await repo.connect()
    try:
        rows = await repo.list_providers_real(period_year=2025, top_n=5)
    finally:
        await repo.close()

    assert len(rows) == 5, f"expected 5 top-providers, got {len(rows)}"
    assert all(isinstance(r, RealProvider) for r in rows)
    assert all(r.supplier_rut for r in rows), "every row has a non-empty RUT"
    assert all(r.supplier_name for r in rows), "every row has a non-empty name"

    # Decreasing total_amount_clp (NULLS LAST — but top-5 should all be
    # non-null since they are the highest spenders).
    amounts = [r.total_amount_clp for r in rows]
    assert all(a is not None for a in amounts), "top-5 should have non-null spend"
    for earlier, later in pairwise(amounts):
        assert earlier >= later, f"not decreasing: {earlier} < {later}"


async def test_list_providers_real_excludes_synthetic() -> None:
    """Default ``exclude_synthetic=True`` returns only verified RUTs."""
    repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    await repo.connect()
    try:
        rows = await repo.list_providers_real(period_year=2025, top_n=10)
    finally:
        await repo.close()

    assert len(rows) > 0, "expected at least one non-synthetic provider"
    assert all(not r.is_synthetic_rut for r in rows), (
        "every returned row must have is_synthetic_rut=False"
    )


# ---------------------------------------------------------------------------
# resolve_supplier_code.
# ---------------------------------------------------------------------------


async def test_resolve_supplier_code_for_top_provider() -> None:
    """Pick the highest-spend provider and resolve their supplier_code."""
    repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    await repo.connect()
    try:
        top = await repo.list_providers_real(period_year=2025, top_n=1)
        assert top, "no providers for 2025 — cannot run resolver test"
        top_rut = top[0].supplier_rut

        code = await repo.resolve_supplier_code(top_rut, period_year=2025)
    finally:
        await repo.close()

    # The resolver falls back to ``NULL supplier_code`` filtering — a
    # provider with a known RUT but no ``supplier_code`` hits the LIMIT 1
    # with no row and returns ``None``. Top spenders generally DO have a
    # code (they are the ones who transact), but we don't hard-assert on
    # that — assert only on the type contract.
    if code is not None:
        assert isinstance(code, str)
        assert code, "supplier_code should be a non-empty string when present"


async def test_resolve_supplier_code_unknown_rut_returns_none() -> None:
    """An obviously fake RUT resolves to None, not an exception."""
    repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    await repo.connect()
    try:
        # 99999999-9 is a syntactically valid-ish RUT (mod-11 check digit
        # doesn't matter for this query — the resolver is a pure SELECT,
        # the RUT just doesn't exist in the table). If normalize_rut
        # rejects it, fall through to a known-fake form.
        try:
            code = await repo.resolve_supplier_code("99999999-9", period_year=2025)
        except ValueError:
            code = await repo.resolve_supplier_code("11111111-1", period_year=2025)
    finally:
        await repo.close()

    assert code is None, f"expected None for unknown RUT, got {code!r}"


# ---------------------------------------------------------------------------
# ubo_paths_real.
# ---------------------------------------------------------------------------


async def test_ubo_paths_real_for_known_provider() -> None:
    """UBO paths for the top provider validate as RealOwnershipPath rows.

    The real table may or may not have rows for any given provider — we
    assert only that whatever comes back is a valid RealOwnershipPath.
    Zero rows is a legitimate outcome (the provider may simply not have
    UBO data ingested yet).
    """
    repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    await repo.connect()
    try:
        top = await repo.list_providers_real(period_year=2025, top_n=1)
        assert top, "no providers for 2025 — cannot run UBO test"
        top_rut = top[0].supplier_rut

        paths = await repo.ubo_paths_real(top_rut)
    finally:
        await repo.close()

    # Empty is allowed; whatever is returned must be well-typed.
    assert all(isinstance(p, RealOwnershipPath) for p in paths)
    for p in paths:
        assert p.provider_rut, "provider_rut must be non-empty"
        assert p.ubo_rut, "ubo_rut must be non-empty"
        assert p.path_depth >= 0, "path_depth must be non-negative"


# ---------------------------------------------------------------------------
# provider_alerts_real.
# ---------------------------------------------------------------------------


async def test_provider_alerts_real_filter_by_link_type() -> None:
    """``link_types=('family',)`` returns only rows with link_type='family'.

    Strategy: scan the top-N providers until we find one with at least
    one family alert in 2025, then assert the filter works. If no
    provider in the top-20 has any family alert, skip — the test cannot
    run meaningfully without a target.
    """
    repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    await repo.connect()
    try:
        top = await repo.list_providers_real(period_year=2025, top_n=20)
        target_rut: str | None = None
        for p in top:
            alerts = await repo.provider_alerts_real(
                p.supplier_rut,
                period_year=2025,
                link_types=("family",),
            )
            if alerts:
                target_rut = p.supplier_rut
                break

        if target_rut is None:
            pytest.skip("no top-20 provider has a family alert for 2025")

        rows = await repo.provider_alerts_real(
            target_rut,
            period_year=2025,
            link_types=("family",),
        )
    finally:
        await repo.close()

    assert len(rows) > 0
    assert all(isinstance(r, RealProviderAlert) for r in rows)
    assert all(r.link_type == "family" for r in rows), (
        f"link_type filter leaked non-family rows: "
        f"{[r.link_type for r in rows if r.link_type != 'family']}"
    )
    # Spot-check: every row should also respect the period_year filter.
    assert all(r.period_year == 2025 for r in rows)


# ---------------------------------------------------------------------------
# Amount-type sanity: decimals round-trip cleanly through pydantic.
# ---------------------------------------------------------------------------


async def test_list_providers_real_amounts_are_decimal() -> None:
    """``total_amount_clp`` comes back as a ``Decimal`` (pydantic coerced)."""
    repo = MinistriesRepo(dsn=os.environ["MINISTRIES_DSN"])
    await repo.connect()
    try:
        rows = await repo.list_providers_real(period_year=2025, top_n=3)
    finally:
        await repo.close()

    assert rows
    for r in rows:
        assert isinstance(r.total_amount_clp, Decimal), (
            f"expected Decimal, got {type(r.total_amount_clp).__name__}"
        )
