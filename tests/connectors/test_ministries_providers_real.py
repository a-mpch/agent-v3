"""ministries.providers connector tests.

Exercises ``MinistriesRepo.list_providers_real`` and
``MinistriesRepo.resolve_supplier_code`` — the two real-schema methods
that turn ``ministries.providers`` into (a) a top-N-by-spend feed for
the pipeline's seed stage and (b) the RUT <-> supplier_code bridge
that lets Chilecompra queries proceed without a ``supplier_rut``
column.

Every seed RUT carries a valid Chilean mod-11 check digit; RUTs are
stored dash-free (``79690660K``) to mirror the upstream loader format.
The connector query issues ``IN ($dashed, $dashfree)`` so either
presentation from a caller resolves identically.

"""

from __future__ import annotations

import pytest

from audit_agents.connectors.ministries import MinistriesRepo
from audit_agents.connectors.real_types import RealProvider

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# list_providers_real.
# ---------------------------------------------------------------------------


async def test_list_providers_real_orders_by_spend_desc(
    ministries_providers_real_dsn: str,
) -> None:
    """top_n=3 returns the three largest-spend rows in descending order.

    2025 seed: A=500M, B=300M, C=100M (D synthetic is hidden). So the
    top-3 must be A, B, C with amounts monotonically decreasing.
    """
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        rows = await repo.list_providers_real(period_year=2025, top_n=3)
    finally:
        await repo.close()

    assert len(rows) == 3
    assert [r.supplier_rut for r in rows] == ["79690660-K", "76086428-5", "96929960-7"]
    amounts = [r.total_amount_clp for r in rows]
    assert amounts == sorted(amounts, reverse=True)


async def test_list_providers_real_filters_period_year(
    ministries_providers_real_dsn: str,
) -> None:
    """period_year=2024 returns only 2024 rows — no leakage from 2025."""
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        rows_2024 = await repo.list_providers_real(period_year=2024, top_n=10)
        rows_2025 = await repo.list_providers_real(period_year=2025, top_n=10)
    finally:
        await repo.close()

    assert all(r.period_year == 2024 for r in rows_2024)
    assert all(r.period_year == 2025 for r in rows_2025)
    # 2024 seed has Provider A plus two Provider E rows = 3 rows.
    assert len(rows_2024) == 3
    # 2025 seed has A, B, C (D is synthetic, hidden by default).
    assert len(rows_2025) == 3


async def test_list_providers_real_excludes_synthetic_by_default(
    ministries_providers_real_dsn: str,
) -> None:
    """is_synthetic_rut=true rows are hidden unless the caller opts in.

    Provider D is synthetic in 2025 seed. The default query must exclude
    it even though its spend (50M) would otherwise place it 4th.
    """
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        rows = await repo.list_providers_real(period_year=2025, top_n=10)
    finally:
        await repo.close()

    ruts = {r.supplier_rut for r in rows}
    assert "11111111-1" not in ruts, "synthetic provider must be hidden by default"
    assert all(not r.is_synthetic_rut for r in rows)


async def test_list_providers_real_includes_synthetic_when_requested(
    ministries_providers_real_dsn: str,
) -> None:
    """exclude_synthetic=False surfaces is_synthetic_rut=true rows too."""
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        rows = await repo.list_providers_real(period_year=2025, top_n=10, exclude_synthetic=False)
    finally:
        await repo.close()

    # 2025 seed has 4 rows total (A, B, C + synthetic D).
    assert len(rows) == 4
    ruts = {r.supplier_rut for r in rows}
    assert "11111111-1" in ruts


async def test_list_providers_real_returns_real_provider_shape(
    ministries_providers_real_dsn: str,
) -> None:
    """Rows validate as RealProvider; RUT emerges in canonical dashed form.

    Upstream stores ``79690660K`` (dash-free). The Pydantic validator
    in ``RealProvider`` normalises it to ``79690660-K`` on the way out.
    """
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        rows = await repo.list_providers_real(period_year=2025, top_n=1)
    finally:
        await repo.close()

    assert len(rows) == 1
    assert isinstance(rows[0], RealProvider)
    assert rows[0].supplier_rut == "79690660-K"
    assert rows[0].supplier_code == "SC-A-2025"
    assert rows[0].supplier_name == "ACME SA"


async def test_list_providers_real_top_n_limit(
    ministries_providers_real_dsn: str,
) -> None:
    """top_n=2 returns exactly 2 rows (the two largest)."""
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        rows = await repo.list_providers_real(period_year=2025, top_n=2)
    finally:
        await repo.close()

    assert len(rows) == 2
    assert [r.supplier_rut for r in rows] == ["79690660-K", "76086428-5"]


# ---------------------------------------------------------------------------
# resolve_supplier_code.
# ---------------------------------------------------------------------------


async def test_resolve_supplier_code_returns_code_for_known_rut(
    ministries_providers_real_dsn: str,
) -> None:
    """Provider A in 2025 resolves to SC-A-2025."""
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        code = await repo.resolve_supplier_code("79690660-K", period_year=2025)
    finally:
        await repo.close()

    assert code == "SC-A-2025"


async def test_resolve_supplier_code_normalizes_input_rut(
    ministries_providers_real_dsn: str,
) -> None:
    """Dashed / dash-free / dotted inputs all resolve to the same code."""
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        code_dashed = await repo.resolve_supplier_code("79690660-K", period_year=2025)
        code_dashfree = await repo.resolve_supplier_code("79690660K", period_year=2025)
        code_dotted = await repo.resolve_supplier_code("79.690.660-K", period_year=2025)
    finally:
        await repo.close()

    assert code_dashed == code_dashfree == code_dotted == "SC-A-2025"


async def test_resolve_supplier_code_returns_none_for_unknown_rut(
    ministries_providers_real_dsn: str,
) -> None:
    """Unknown but valid RUT returns None, not a raise."""
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        # Valid mod-11 RUT, no seed row.
        code = await repo.resolve_supplier_code("12345678-5", period_year=2025)
    finally:
        await repo.close()

    assert code is None


async def test_resolve_supplier_code_respects_period_year(
    ministries_providers_real_dsn: str,
) -> None:
    """Same RUT in different years maps to different supplier_codes.

    Provider A is seeded twice — once in 2025 (SC-A-2025) and once in
    2024 (SC-A-2024). The resolver must return the year-appropriate
    code, not collapse the two rows.
    """
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        code_2025 = await repo.resolve_supplier_code("79690660-K", period_year=2025)
        code_2024 = await repo.resolve_supplier_code("79690660-K", period_year=2024)
        code_2023 = await repo.resolve_supplier_code("79690660-K", period_year=2023)
    finally:
        await repo.close()

    assert code_2025 == "SC-A-2025"
    assert code_2024 == "SC-A-2024"
    # No 2023 seed row for Provider A -> None.
    assert code_2023 is None


async def test_resolve_supplier_code_prefers_highest_spend_when_multiple_rows(
    ministries_providers_real_dsn: str,
) -> None:
    """If a RUT has multiple rows in the same year, pick highest spend.

    Provider E has two 2024 rows — ``SC-E-2024-LOW`` (500k) and
    ``SC-E-2024-HIGH`` (900M). The resolver's ``ORDER BY
    total_amount_clp DESC`` must pick the 900M row.
    """
    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        code = await repo.resolve_supplier_code("22222222-2", period_year=2024)
    finally:
        await repo.close()

    assert code == "SC-E-2024-HIGH"
