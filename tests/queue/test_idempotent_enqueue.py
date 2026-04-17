"""`enqueue` is idempotent per `audit_run_id`.

Re-enqueueing the same `(audit_run_id, supplier_rut, fiscal_year)` triple
is a no-op (the UNIQUE key absorbs the duplicate). A *different*
`audit_run_id` re-inserts, which is the replay semantics: replays of
the same run merge; replays with a fresh run append.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest_asyncio

from audit_agents.queue import ops as queue_ops


@pytest_asyncio.fixture
async def pool(app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(app_dsn)
    try:
        yield p
    finally:
        await p.close()


def _rows(run_id: uuid.UUID) -> list[queue_ops.EnqueueRow]:
    return [
        queue_ops.EnqueueRow(
            audit_run_id=run_id,
            supplier_rut="11111111-1",
            fiscal_year=2025,
            priority=5,
        ),
        queue_ops.EnqueueRow(
            audit_run_id=run_id,
            supplier_rut="22222222-2",
            fiscal_year=2025,
            priority=5,
        ),
        queue_ops.EnqueueRow(
            audit_run_id=run_id,
            supplier_rut="33333333-3",
            fiscal_year=2025,
            priority=5,
        ),
    ]


async def test_enqueue_is_idempotent_for_same_run(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    inserted = await queue_ops.enqueue(pool, audit_run_id=run_id, rows=_rows(run_id))
    assert inserted == 3

    # Re-insert the same triples under the same run → 0 new rows.
    inserted_again = await queue_ops.enqueue(pool, audit_run_id=run_id, rows=_rows(run_id))
    assert inserted_again == 0

    async with pool.acquire() as conn:
        total = await conn.fetchval(
            "SELECT count(*) FROM provider_jobs WHERE audit_run_id = $1", run_id
        )
    assert total == 3


async def test_enqueue_under_new_run_id_appends(pool: asyncpg.Pool) -> None:
    run_a = uuid.uuid4()
    run_b = uuid.uuid4()
    await queue_ops.enqueue(pool, audit_run_id=run_a, rows=_rows(run_a))
    inserted = await queue_ops.enqueue(pool, audit_run_id=run_b, rows=_rows(run_b))
    assert inserted == 3, "Different audit_run_id must append new rows"
    async with pool.acquire() as conn:
        total = await conn.fetchval("SELECT count(*) FROM provider_jobs")
    assert total == 6
