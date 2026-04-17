"""DIPRES connector tests."""

from __future__ import annotations

import asyncpg
import pytest

from audit_agents.connectors.dipres import DipresRepo
from audit_agents.connectors.errors import UpstreamWriteAttempted
from audit_agents.connectors.types import Transfer, TransferMismatchRow

pytestmark = pytest.mark.asyncio


async def test_get_transfers_by_counterpart_shape(dipres_dsn: str) -> None:
    """Transfers filtered by counterpart_rut + year return typed rows."""
    repo = DipresRepo(dsn=dipres_dsn)
    await repo.connect()
    try:
        rows = await repo.get_transfers_by_counterpart(rut="11111111-1", year=2025)
    finally:
        await repo.close()

    assert len(rows) == 1
    assert isinstance(rows[0], Transfer)
    assert rows[0].counterpart_rut == "11111111-1"
    assert rows[0].amount_clp == 5_000_000


async def test_get_transfer_mismatches_shape(dipres_dsn: str) -> None:
    """DIPRES-only slice returns every raw cartera transfer for the
    supplier's OC ids. Allow-list filtering is done by the tool layer
    via `AliasRepo` on the app-DB pool — NOT in this SQL.

    Supplier 22-* has OC-2025-0002 paid to counterpart 70000001-1.
    Supplier 33-* has OC-2025-0003 paid to counterpart 80000002-2
    (which is whitelisted — but the DIPRES connector returns it raw;
    filtering happens in the tool). Both appear in the raw output.
    """
    repo = DipresRepo(dsn=dipres_dsn)
    await repo.connect()
    try:
        mismatches_22 = await repo.get_transfer_mismatches(
            ["OC-2025-0002"], 2025, supplier_rut="22222222-2"
        )
        mismatches_33 = await repo.get_transfer_mismatches(
            ["OC-2025-0003"], 2025, supplier_rut="33333333-3"
        )
    finally:
        await repo.close()

    assert len(mismatches_22) == 1
    assert isinstance(mismatches_22[0], TransferMismatchRow)
    assert mismatches_22[0].actual_counterpart_rut == "70000001-1"
    assert mismatches_22[0].expected_counterpart_rut == "22222222-2"

    # The raw DIPRES slice returns the 33/80 transfer even though it
    # IS allow-listed; allow-list filtering is the tool layer's job now.
    assert len(mismatches_33) == 1
    assert mismatches_33[0].actual_counterpart_rut == "80000002-2"
    assert mismatches_33[0].expected_counterpart_rut == "33333333-3"


async def test_get_transfer_mismatches_empty_oc_list_short_circuits(
    dipres_dsn: str,
) -> None:
    """Passing an empty OC list must fast-path to `[]`."""
    repo = DipresRepo(dsn=dipres_dsn)
    await repo.connect()
    try:
        rows = await repo.get_transfer_mismatches([], 2025, supplier_rut="11111111-1")
    finally:
        await repo.close()
    assert rows == []


async def test_connection_is_read_only(dipres_dsn: str) -> None:
    repo = DipresRepo(dsn=dipres_dsn)
    await repo.connect()
    try:
        with pytest.raises((UpstreamWriteAttempted, asyncpg.PostgresError)):
            async with repo.acquire() as conn:
                await conn.execute(
                    "INSERT INTO cartera (document_id, purchase_order_id, counterpart_rut, "
                    "amount_clp, transfer_date, cartera_source, fiscal_year) "
                    "VALUES ('DEV-HACK','OC-2025-0001','11-1',1,'2025-01-01','devengos',2025)"
                )
    finally:
        await repo.close()
