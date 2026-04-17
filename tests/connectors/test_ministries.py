"""Ministries connector tests."""

from __future__ import annotations

import asyncpg
import pytest

from audit_agents.connectors.errors import UpstreamWriteAttempted
from audit_agents.connectors.ministries import MinistriesRepo
from audit_agents.connectors.types import FamilyConflictRow, OwnershipPath

pytestmark = pytest.mark.asyncio


async def test_ubo_paths_lookup_shape(ministries_dsn: str) -> None:
    """UBO paths for supplier 22-* include both beneficial owner and shareholder rows."""
    repo = MinistriesRepo(dsn=ministries_dsn)
    await repo.connect()
    try:
        rows = await repo.ubo_paths_lookup(rut="22222222-2", max_hops=3)
    finally:
        await repo.close()

    assert len(rows) == 2
    assert all(isinstance(r, OwnershipPath) for r in rows)
    owners = sorted(r.owner_rut for r in rows)
    assert owners == ["55555555-5", "66666666-6"]


async def test_list_family_conflicts_shape(ministries_dsn: str) -> None:
    """v_all_family_conflicts returns the seed row for provider 11-*."""
    repo = MinistriesRepo(dsn=ministries_dsn)
    await repo.connect()
    try:
        rows = await repo.list_family_conflicts(rut="11111111-1")
    finally:
        await repo.close()

    assert len(rows) == 1
    assert isinstance(rows[0], FamilyConflictRow)
    assert rows[0].employee_rut == "88888888-8"
    assert rows[0].relationship == "sibling"


async def test_connection_is_read_only(ministries_dsn: str) -> None:
    repo = MinistriesRepo(dsn=ministries_dsn)
    await repo.connect()
    try:
        with pytest.raises((UpstreamWriteAttempted, asyncpg.PostgresError)):
            async with repo.acquire() as conn:
                await conn.execute(
                    "INSERT INTO ubo_paths "
                    "(supplier_rut, owner_rut, owner_name, role,"
                    " ownership_pct, hops, path_description) "
                    "VALUES ('99-9','00-0','x','director',0,1,'x')"
                )
    finally:
        await repo.close()
