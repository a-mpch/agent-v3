"""`heartbeat_lease` extends `lease_expires_at`; no-op on terminal rows.

`heartbeat_lease` is a
single UPDATE bounded to `status='running'` so a completed / cancelled
job is untouched.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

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


async def _insert_running(pool: asyncpg.Pool, *, rut: str, run: uuid.UUID) -> int:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO provider_jobs (
                audit_run_id, supplier_rut, fiscal_year, priority,
                status, worker_id, lease_expires_at, attempts, started_at
            )
            VALUES ($1, $2, $3, $4, 'running', 'worker-hb',
                    now() + interval '60 seconds', 1, now())
            RETURNING id
            """,
            run,
            rut,
            2025,
            5,
        )
        assert row is not None
        return int(row["id"])


async def test_heartbeat_extends_lease(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    jid = await _insert_running(pool, rut="11111111-1", run=run_id)

    # Renew to 600 seconds — must be ≥ now + 590s.
    await queue_ops.heartbeat_lease(pool, jid, lease_seconds=600)

    async with pool.acquire() as conn:
        new_lease = await conn.fetchval(
            "SELECT lease_expires_at - now() FROM provider_jobs WHERE id = $1",
            jid,
        )
    assert new_lease is not None
    assert isinstance(new_lease, timedelta)
    assert new_lease.total_seconds() >= 590, (
        f"heartbeat must push lease to >=590s; got {new_lease.total_seconds():.1f}s"
    )


async def test_heartbeat_noop_on_done_row(pool: asyncpg.Pool) -> None:
    """A completed / cancelled row must not be revived by a stray heartbeat."""
    run_id = uuid.uuid4()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO provider_jobs (
                audit_run_id, supplier_rut, fiscal_year, priority,
                status, completed_at
            )
            VALUES ($1, $2, $3, $4, 'done', now())
            RETURNING id
            """,
            run_id,
            "99999999-9",
            2025,
            5,
        )
        assert row is not None
        jid = int(row["id"])

    # Must not raise. Must not flip the row back to running.
    await queue_ops.heartbeat_lease(pool, jid, lease_seconds=999)

    async with pool.acquire() as conn:
        status = await conn.fetchval("SELECT status FROM provider_jobs WHERE id = $1", jid)
        lease = await conn.fetchval("SELECT lease_expires_at FROM provider_jobs WHERE id = $1", jid)
    assert status == "done"
    assert lease is None, "heartbeat must NOT touch a terminal row"


async def test_mark_done_clears_lease(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    jid = await _insert_running(pool, rut="77777777-7", run=run_id)
    await queue_ops.mark_done(pool, jid)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, lease_expires_at, worker_id, completed_at "
            "FROM provider_jobs WHERE id = $1",
            jid,
        )
    assert row is not None
    assert row["status"] == "done"
    assert row["lease_expires_at"] is None
    assert row["worker_id"] is None
    assert row["completed_at"] is not None


async def test_mark_failed_or_retry_retries_while_under_attempts(
    pool: asyncpg.Pool,
) -> None:
    run_id = uuid.uuid4()
    jid = await _insert_running(pool, rut="55555555-5", run=run_id)
    # Attempts starts at 1 (the dequeue that led to running).
    status = await queue_ops.mark_failed_or_retry(
        pool, jid, error_note="transient 429", max_attempts=3
    )
    assert status == "retry"
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, error_note, lease_expires_at FROM provider_jobs WHERE id = $1",
            jid,
        )
    assert row is not None
    assert row["status"] == "queued"
    assert row["error_note"] == "transient 429"
    assert row["lease_expires_at"] is None


async def test_mark_failed_or_retry_gives_up_past_max(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO provider_jobs (
                audit_run_id, supplier_rut, fiscal_year, priority,
                status, worker_id, lease_expires_at, attempts, started_at
            )
            VALUES ($1, $2, $3, $4, 'running', 'w', now() + interval '60 seconds', 3, now())
            RETURNING id
            """,
            run_id,
            "66666666-6",
            2025,
            5,
        )
        assert row is not None
        jid = int(row["id"])
    status = await queue_ops.mark_failed_or_retry(
        pool, jid, error_note="final fail", max_attempts=3
    )
    assert status == "failed"
    async with pool.acquire() as conn:
        s = await conn.fetchval("SELECT status FROM provider_jobs WHERE id = $1", jid)
    assert s == "failed"
