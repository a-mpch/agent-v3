"""Per-supplier advisory lock tests.

Two concurrent workers MUST NOT both claim the same `supplier_rut`.
Enforcement: `pg_try_advisory_xact_lock(hashtext(supplier_rut))` predicate
inside the dequeue UPDATE. The lock is xact-scoped
and released on commit/rollback.

Tests in this module:
  1. SQL-string inspection — the advisory-lock predicate must be present.
  2. Two-worker race on identical `supplier_rut` → only one claims.
  3. Mixed RUTs → two workers get different rows concurrently.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest_asyncio

from audit_agents.queue import ops as queue_ops


@pytest_asyncio.fixture
async def pool_a(app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(app_dsn)
    try:
        yield p
    finally:
        await p.close()


@pytest_asyncio.fixture
async def pool_b(app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(app_dsn)
    try:
        yield p
    finally:
        await p.close()


def test_dequeue_sql_contains_advisory_lock_predicate() -> None:
    """Advisory lock MUST be inside the dequeue SQL.

    Failure of this probe means the SQL-string was refactored away from the
    canonical CTE. Any replacement that preserves the semantics
    MUST keep the `pg_try_advisory_xact_lock(hashtext(supplier_rut))` call
    inline with the candidate-row selection so collisions release at
    commit/rollback.
    """
    sql = queue_ops.DEQUEUE_SQL
    assert "pg_try_advisory_xact_lock" in sql, "dequeue SQL must use pg_try_advisory_xact_lock"
    assert "hashtext(" in sql, "advisory lock key must come from hashtext(supplier_rut)"
    assert "supplier_rut" in sql
    assert "SKIP LOCKED" in sql.upper()
    assert "FOR UPDATE" in sql.upper()


def test_advisory_lock_is_in_outer_update_not_inner_select() -> None:
    """Regression coverage for advisory-lock predicate placement.
    sit in the outer UPDATE's WHERE clause, not in the inner SELECT.

    The existing string-contains test passes regardless of placement,
    but per the `ops.py` module docstring (and the asyncpg/postgres
    mailing list thread it references) placing the try-lock on the
    inner SELECT interacts badly with SKIP LOCKED's transient-conflict
    semantics — a losing worker removes the row from its own candidate
    view without releasing the lock, and the row may become uneligible
    even for other workers. The correct placement is on the outer
    UPDATE: losers fail the predicate, the UPDATE filters them out,
    and the row stays queued for the next dequeue.

    This test uses a regex to assert the ordering:
    `FROM picked` must appear before the try-lock call, and the
    try-lock call must NOT appear anywhere between the start of the
    inner `SELECT id FROM provider_jobs` and the end of that inner
    CTE (i.e., before `FROM picked`).
    """
    import re

    sql = queue_ops.DEQUEUE_SQL

    # Find the offsets of the inner SELECT boundaries and the try-lock call.
    inner_select_match = re.search(r"SELECT\s+id\s+FROM\s+provider_jobs", sql)
    assert inner_select_match is not None, "inner CTE SELECT shape changed"
    inner_select_start = inner_select_match.start()

    from_picked_match = re.search(r"\bFROM\s+picked\b", sql)
    assert from_picked_match is not None, "outer UPDATE must join `picked` CTE"
    from_picked_start = from_picked_match.start()

    advisory_match = re.search(r"pg_try_advisory_xact_lock\s*\(", sql)
    assert advisory_match is not None, "advisory lock call missing"
    advisory_start = advisory_match.start()

    # Invariant: the lock call must come AFTER `FROM picked`, which is the
    # boundary between inner CTE and outer UPDATE. Any placement before it
    # (i.e., inside the inner SELECT) is the buggy shape this test guards.
    assert advisory_start > from_picked_start, (
        "pg_try_advisory_xact_lock(...) must live in "
        "the OUTER UPDATE's WHERE clause (after `FROM picked`), not in the "
        "inner SELECT. Current SQL places it at offset "
        f"{advisory_start}, before `FROM picked` at {from_picked_start}."
    )

    # Defensive second check — there must be no try-lock call BETWEEN the
    # inner SELECT and `FROM picked` (i.e., inside the inner CTE body).
    inner_body = sql[inner_select_start:from_picked_start]
    assert "pg_try_advisory_xact_lock" not in inner_body, (
        f"advisory-lock predicate leaked into the inner CTE. Inner body snippet: {inner_body!r}"
    )


async def test_two_workers_same_supplier_rut_only_one_claims(
    pool_a: asyncpg.Pool, pool_b: asyncpg.Pool, app_dsn: str
) -> None:
    """One row, one supplier_rut — only ONE of two parallel workers gets it."""
    run_id = uuid.uuid4()
    async with pool_a.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority)
            VALUES ($1, $2, $3, $4)
            """,
            run_id,
            "11111111-1",
            2025,
            5,
        )

    # Launch both dequeues in parallel.
    results = await asyncio.gather(
        queue_ops.dequeue(pool_a, worker_id="w-a"),
        queue_ops.dequeue(pool_b, worker_id="w-b"),
    )
    hits = [r for r in results if r is not None]
    assert len(hits) == 1, f"Exactly one worker must claim the row (got {len(hits)}): {results}"


async def test_two_workers_different_suppliers_get_different_rows(
    pool_a: asyncpg.Pool, pool_b: asyncpg.Pool
) -> None:
    """Two queued rows with DIFFERENT supplier_rut → both claimed concurrently."""
    run_id = uuid.uuid4()
    async with pool_a.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority)
            VALUES ($1, $2, $3, $4), ($1, $5, $3, $4)
            """,
            run_id,
            "11111111-1",
            2025,
            5,
            "22222222-2",
        )

    results = await asyncio.gather(
        queue_ops.dequeue(pool_a, worker_id="w-a"),
        queue_ops.dequeue(pool_b, worker_id="w-b"),
    )
    claimed_ruts = {r.supplier_rut for r in results if r is not None}
    assert claimed_ruts == {"11111111-1", "22222222-2"}, (
        f"Different-supplier rows must be claimable in parallel: {results}"
    )
