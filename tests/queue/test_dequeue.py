"""`dequeue` picks `(priority ASC, id ASC)` rows.

Lower `priority` numeric value = higher dispatch precedence per the
DDL comment ("low number = higher priority") and the
dequeue CTE `ORDER BY priority, id`.

Covers:
  - priority ordering (not insertion ordering)
  - tiebreak by id (FIFO within a priority bucket)
  - empty queue returns None
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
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


async def _insert(pool: asyncpg.Pool, *, rut: str, prio: int, run: uuid.UUID) -> int:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority)
            VALUES ($1, $2, $3, $4)
            RETURNING id
            """,
            run,
            rut,
            2025,
            prio,
        )
        assert row is not None
        return int(row["id"])


async def test_dequeue_orders_by_priority_then_id(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    # Insert order: p=10, p=5, p=1  (insertion order 1, 2, 3)
    id_high_prio_num = await _insert(pool, rut="11111111-1", prio=10, run=run_id)
    id_mid_prio_num = await _insert(pool, rut="22222222-2", prio=5, run=run_id)
    id_low_prio_num = await _insert(pool, rut="33333333-3", prio=1, run=run_id)

    # Lower priority number = higher precedence.
    first = await queue_ops.dequeue(pool, worker_id="w-1")
    second = await queue_ops.dequeue(pool, worker_id="w-2")
    third = await queue_ops.dequeue(pool, worker_id="w-3")

    assert first is not None and first.job_id == id_low_prio_num
    assert second is not None and second.job_id == id_mid_prio_num
    assert third is not None and third.job_id == id_high_prio_num

    fourth = await queue_ops.dequeue(pool, worker_id="w-4")
    assert fourth is None


async def test_dequeue_fifo_within_priority_bucket(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    a = await _insert(pool, rut="aa11111111-1", prio=5, run=run_id)
    b = await _insert(pool, rut="bb22222222-2", prio=5, run=run_id)
    c = await _insert(pool, rut="cc33333333-3", prio=5, run=run_id)

    got = [
        (await queue_ops.dequeue(pool, worker_id=f"w-{i}")).job_id  # type: ignore[union-attr]
        for i in range(3)
    ]
    assert got == [a, b, c]


async def test_dequeue_marks_running_with_lease_and_worker(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    jid = await _insert(pool, rut="44444444-4", prio=5, run=run_id)
    claimed = await queue_ops.dequeue(pool, worker_id="worker-claim", lease_seconds=120)
    assert claimed is not None
    assert claimed.job_id == jid
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, worker_id, lease_expires_at, attempts, started_at "
            "FROM provider_jobs WHERE id = $1",
            jid,
        )
    assert row is not None
    assert row["status"] == "running"
    assert row["worker_id"] == "worker-claim"
    assert row["attempts"] == 1
    assert row["started_at"] is not None
    assert row["lease_expires_at"] is not None


@pytest.mark.asyncio
async def test_dequeue_empty_returns_none(pool: asyncpg.Pool) -> None:
    result = await queue_ops.dequeue(pool, worker_id="w-lonely")
    assert result is None
