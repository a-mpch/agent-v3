"""Stale-lease recovery tests.

A row with `status='running'` and `lease_expires_at < now()` is re-dequeued
by a fresh worker.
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


async def test_stale_lease_is_recoverable(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO provider_jobs (
                audit_run_id, supplier_rut, fiscal_year, priority,
                status, lease_expires_at, worker_id, attempts, started_at
            )
            VALUES ($1, $2, $3, $4, 'running',
                    now() - interval '1 minute', 'dead_worker', 1, now() - interval '2 minutes')
            RETURNING id
            """,
            run_id,
            "99999999-9",
            2025,
            5,
        )
        assert row is not None
        jid = int(row["id"])

    # A fresh worker must pick up the row with an expired lease.
    claimed = await queue_ops.dequeue(pool, worker_id="worker-recovery", lease_seconds=300)
    assert claimed is not None, "stale lease must be eligible for re-dequeue"
    assert claimed.job_id == jid

    async with pool.acquire() as conn:
        row2 = await conn.fetchrow(
            "SELECT status, worker_id, lease_expires_at, attempts FROM provider_jobs WHERE id=$1",
            jid,
        )
    assert row2 is not None
    assert row2["status"] == "running"
    assert row2["worker_id"] == "worker-recovery"
    # Attempts counter incremented by the recovery pick-up (1 -> 2).
    assert row2["attempts"] == 2
    # Fresh lease is now in the future.
    assert row2["lease_expires_at"] is not None
