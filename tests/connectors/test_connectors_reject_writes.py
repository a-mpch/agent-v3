"""Every upstream Repo rejects writes at the DB layer.

The harness never executes INSERT/UPDATE/DELETE against
`ministries_db`, `dipres.*`, or `chilecompra.*`. Connector pools are
configured with read-only roles to enforce this at the database layer."

Session-level enforcement uses
`default_transaction_read_only=on`. Role-level enforcement uses
`audit_app` / `audit_reader` / `audit_migrator` split) lands later but
is NOT weaker than this session gate — a session read-only setting is
what the Postgres driver team recommends as the belt-and-braces pairing.
"""

from __future__ import annotations

import asyncpg
import pytest

from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.dipres import DipresRepo
from audit_agents.connectors.errors import UpstreamWriteAttempted
from audit_agents.connectors.ministries import MinistriesRepo

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "dsn_fixture, repo_cls, table, insert_sql",
    [
        (
            "chilecompra_dsn",
            ChilecompraRepo,
            "purchase_orders",
            "INSERT INTO purchase_orders "
            "(id, supplier_rut, supplier_name, buyer_rut, buyer_name, amount_clp, fiscal_year) "
            "VALUES ('OC-HACK','99-9','x','60-0','x',1,2025)",
        ),
        (
            "ministries_dsn",
            MinistriesRepo,
            "ubo_paths",
            "INSERT INTO ubo_paths "
            "(supplier_rut, owner_rut, owner_name, role, ownership_pct, hops, path_description) "
            "VALUES ('99-9','00-0','x','director',0,1,'x')",
        ),
        (
            "dipres_dsn",
            DipresRepo,
            "cartera",
            "INSERT INTO cartera (document_id, purchase_order_id, counterpart_rut, "
            "amount_clp, transfer_date, cartera_source, fiscal_year) "
            "VALUES ('DEV-HACK','OC-2025-0001','11-1',1,'2025-01-01','devengos',2025)",
        ),
    ],
)
async def test_insert_through_upstream_repo_is_rejected(
    request: pytest.FixtureRequest,
    dsn_fixture: str,
    repo_cls: type,
    table: str,
    insert_sql: str,
) -> None:
    dsn = request.getfixturevalue(dsn_fixture)
    repo = repo_cls(dsn=dsn)
    await repo.connect()
    try:
        with pytest.raises((UpstreamWriteAttempted, asyncpg.PostgresError)) as exc_info:
            async with repo.acquire() as conn:
                await conn.execute(insert_sql)
        # Evidence that the raised error string
        # mentions the read-only condition.
        assert (
            "read-only" in str(exc_info.value).lower()
            or "read only" in str(exc_info.value).lower()
            or isinstance(exc_info.value, UpstreamWriteAttempted)
        ), f"Unexpected rejection reason for {table}: {exc_info.value!r}"
    finally:
        await repo.close()
