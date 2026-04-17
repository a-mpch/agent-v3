"""Ministries real-schema connector tests.

These tests exercise ``MinistriesRepo.ubo_paths_real`` and
``MinistriesRepo.provider_alerts_real`` — the real-schema adapters that
read ``ministries.ubo_paths`` + ``ministries.provider_alerts`` as they
exist upstream (live-schema probe 2026-04-20) and return the Pydantic
row models (``RealOwnershipPath`` /
``RealProviderAlert``).

The existing fixture-shape methods (``ubo_paths_lookup`` /
``list_family_conflicts``) remain untouched; a future feature flag can
flag that picks one or the other at runtime. Until then both live
side-by-side on the same class.

All tests in this module depend on ``ministries_real_dsn`` (the
``ministries_test`` DB seeded with ``tests/fixtures/schema/
ministries_real.sql``). Every seeded RUT has a valid mod-11 check
digit so ``RealOwnershipPath.model_validate`` /
``RealProviderAlert.model_validate`` accepts the rows without raising.

Canonical <-> dash-free RUT cheat-sheet (used by the seed + assertions):

    79690660-K  <->  79690660K       (Provider A)
    76086428-5  <->  760864285       (Provider B)
    10000050-4  <->  100000504       (UBO: Juan Perez)
    10000069-5  <->  100000695       (UBO: Maria Gonzalez)
    10000085-7  <->  100000857       (UBO: Pedro Soto)
    10000103-9  <->  100001039       (UBO: deep leaf person)
    11111111-1  <->  111111111       (UBO: Otro Socio - Provider B)
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from audit_agents.connectors.ministries import MinistriesRepo
from audit_agents.connectors.real_types import RealOwnershipPath, RealProviderAlert

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# ubo_paths_real.
# ---------------------------------------------------------------------------


async def test_ubo_paths_real_returns_normalized_ruts(ministries_real_dsn: str) -> None:
    """Input dashed RUT returns rows whose RUTs are canonical dashed form.

    The real table stores RUTs without a dash (``79690660K``). The
    Pydantic validator in ``RealOwnershipPath`` normalises every RUT to
    the canonical dashed form on the way out — callers never see the
    upstream storage quirk.
    """
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows = await repo.ubo_paths_real("79690660-K", max_depth=5)
    finally:
        await repo.close()

    assert len(rows) == 3
    assert all(isinstance(r, RealOwnershipPath) for r in rows)
    assert all(r.provider_rut == "79690660-K" for r in rows)
    ubos = [r.ubo_rut for r in rows]
    assert ubos == ["10000050-4", "10000069-5", "10000085-7"]


async def test_ubo_paths_real_accepts_dashfree_input(ministries_real_dsn: str) -> None:
    """Input ``79690660K`` (dash-free) hits the same rows as dashed form.

    This is the whole reason the query uses ``IN ($1, $2)`` — the
    upstream format is ambiguous and either spelling must resolve.
    """
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows_dashfree = await repo.ubo_paths_real("79690660K", max_depth=5)
        rows_dashed = await repo.ubo_paths_real("79690660-K", max_depth=5)
    finally:
        await repo.close()

    assert len(rows_dashfree) == 3
    assert [r.ubo_rut for r in rows_dashfree] == [r.ubo_rut for r in rows_dashed]


async def test_ubo_paths_real_filters_max_depth(ministries_real_dsn: str) -> None:
    """max_depth=5 includes depths 1/3/5 but excludes the depth-7 row."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows_5 = await repo.ubo_paths_real("79690660-K", max_depth=5)
        rows_3 = await repo.ubo_paths_real("79690660-K", max_depth=3)
        rows_10 = await repo.ubo_paths_real("79690660-K", max_depth=10)
    finally:
        await repo.close()

    assert [r.path_depth for r in rows_5] == [1, 3, 5]
    assert [r.path_depth for r in rows_3] == [1, 3]
    assert [r.path_depth for r in rows_10] == [1, 3, 5, 7]


async def test_ubo_paths_real_order_by_depth(ministries_real_dsn: str) -> None:
    """Result ordering is (path_depth ASC, ubo_rut ASC)."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows = await repo.ubo_paths_real("79690660-K", max_depth=10)
    finally:
        await repo.close()

    depths = [r.path_depth for r in rows]
    assert depths == sorted(depths), "rows must be ordered by path_depth ASC"


async def test_ubo_paths_real_returns_empty_for_unknown_rut(
    ministries_real_dsn: str,
) -> None:
    """No seed row for this RUT -> empty list, not an error."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        # 96929960-7 is a valid RUT but has no seeded rows.
        rows = await repo.ubo_paths_real("96929960-7")
    finally:
        await repo.close()

    assert rows == []


async def test_ubo_paths_real_isolates_by_provider(ministries_real_dsn: str) -> None:
    """Provider B's one row must not surface when querying Provider A."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows_a = await repo.ubo_paths_real("79690660-K", max_depth=10)
        rows_b = await repo.ubo_paths_real("76086428-5", max_depth=10)
    finally:
        await repo.close()

    assert all(r.provider_rut == "79690660-K" for r in rows_a)
    assert len(rows_b) == 1
    assert rows_b[0].ubo_rut == "11111111-1"


# ---------------------------------------------------------------------------
# provider_alerts_real.
# ---------------------------------------------------------------------------


async def test_provider_alerts_real_basic_query(ministries_real_dsn: str) -> None:
    """No filters: every seeded alert for Provider A comes back."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows = await repo.provider_alerts_real("79690660-K")
    finally:
        await repo.close()

    # 4 rows for Provider A across 2024 + 2025 and three link_types.
    assert len(rows) == 4
    assert all(isinstance(r, RealProviderAlert) for r in rows)
    assert all(r.provider_rut == "79690660-K" for r in rows)


async def test_provider_alerts_real_filters_period_year(
    ministries_real_dsn: str,
) -> None:
    """period_year=2025 returns only the 3 rows seeded for 2025."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows = await repo.provider_alerts_real("79690660-K", period_year=2025)
    finally:
        await repo.close()

    assert len(rows) == 3
    assert all(r.period_year == 2025 for r in rows)


async def test_provider_alerts_real_filters_link_types(
    ministries_real_dsn: str,
) -> None:
    """link_types=('family',) returns only the one family row."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows_family = await repo.provider_alerts_real("79690660-K", link_types=("family",))
        rows_ownership = await repo.provider_alerts_real("79690660-K", link_types=("ownership",))
        rows_multi = await repo.provider_alerts_real(
            "79690660-K", link_types=("family", "employee")
        )
    finally:
        await repo.close()

    assert len(rows_family) == 1
    assert rows_family[0].link_type == "family"
    assert len(rows_ownership) == 2
    assert all(r.link_type == "ownership" for r in rows_ownership)
    assert len(rows_multi) == 2
    assert {r.link_type for r in rows_multi} == {"family", "employee"}


async def test_provider_alerts_real_filters_combined(ministries_real_dsn: str) -> None:
    """period_year + link_types stack: 2025 AND link_type=family -> 1 row."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows = await repo.provider_alerts_real(
            "79690660-K", period_year=2025, link_types=("family",)
        )
    finally:
        await repo.close()

    assert len(rows) == 1
    assert rows[0].period_year == 2025
    assert rows[0].link_type == "family"
    assert rows[0].linked_person_rut == "10000050-4"


async def test_provider_alerts_real_order_by_effective_pct_desc(
    ministries_real_dsn: str,
) -> None:
    """Higher effective_pct first; NULLs last. Non-null ordering is explicit."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows = await repo.provider_alerts_real("79690660-K")
    finally:
        await repo.close()

    assert len(rows) == 4
    # First two rows carry the non-null effective_pct values in descending
    # order (60.00 > 25.00). The remaining rows are the two NULLs.
    assert rows[0].effective_pct == Decimal("60.0000")
    assert rows[1].effective_pct == Decimal("25.0000")
    assert rows[2].effective_pct is None
    assert rows[3].effective_pct is None


async def test_provider_alerts_real_accepts_dashfree_input(
    ministries_real_dsn: str,
) -> None:
    """Dash-free input RUT resolves to the same rows as dashed input."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows_dashfree = await repo.provider_alerts_real("79690660K")
        rows_dashed = await repo.provider_alerts_real("79690660-K")
    finally:
        await repo.close()

    assert len(rows_dashfree) == len(rows_dashed) == 4
    assert [r.employee_id for r in rows_dashfree] == [r.employee_id for r in rows_dashed]


async def test_provider_alerts_real_isolates_by_provider(
    ministries_real_dsn: str,
) -> None:
    """Provider B alert must not leak into a Provider A query."""
    repo = MinistriesRepo(dsn=ministries_real_dsn)
    await repo.connect()
    try:
        rows_a = await repo.provider_alerts_real("79690660-K")
        rows_b = await repo.provider_alerts_real("76086428-5")
    finally:
        await repo.close()

    assert all(r.provider_rut == "79690660-K" for r in rows_a)
    assert len(rows_b) == 1
    assert rows_b[0].provider_rut == "76086428-5"
    assert rows_b[0].linked_person_rut == "11111111-1"
