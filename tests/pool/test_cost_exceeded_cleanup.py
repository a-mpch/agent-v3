"""Regression coverage for cost-exceeded terminal lease cleanup.

Pre-fix: the happy path (`status='done'`) called
`queue.ops.mark_done` which nulls `lease_expires_at` + `worker_id`
and stamps `completed_at`. The cost-exceeded branch left all three
fields populated — the row still had a stale lease + worker_id long
after the pipeline halted. The dequeue SQL's stale-lease predicate
(`status='running' AND lease_expires_at < now()`) would then eligible
the row once enough wall-clock passed, potentially restarting a
terminal job.

Post-fix: `pool._mark_provider_job_terminal` fires on BOTH paths
('done' AND 'cost_exceeded'), setting:

    status           = <terminal>
    completed_at     = now()
    lease_expires_at = NULL
    worker_id        = NULL

This test enqueues one job, wires a runner that reports a single
stage dollar cost above the per-provider cap so the pipeline halts
immediately, then asserts the final row has null lease/worker state.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from decimal import Decimal
from typing import Any

import asyncpg

from .conftest import canned_outputs, enqueue_fixture_jobs


async def test_cost_exceeded_clears_lease_and_worker(
    app_pool: asyncpg.Pool,
) -> None:
    """After a cost-cap halt, `lease_expires_at IS NULL AND worker_id IS NULL`."""
    from audit_agents.pipeline.pool import run_pool

    rut = "aa22222222-2"
    run_id = uuid.uuid4()
    await enqueue_fixture_jobs(app_pool, ruts=[rut], run_id=run_id)

    rut_outputs = {rut: canned_outputs(rut)}

    class _OverCapResult:
        """Mock Runner result — stage 1 alone already exceeds a $1.50 cap."""

        def __init__(self, out: Any) -> None:
            self.final_output = out
            self.dollars = 2.00

    async def _overcap_runner(agent: Any, _prompt: str, **_kwargs: Any) -> Any:
        return _OverCapResult(rut_outputs[rut][agent.name])

    stop_event = asyncio.Event()

    async def _drain_stopper() -> None:
        while True:
            async with app_pool.acquire() as conn:
                q = await conn.fetchval(
                    "SELECT COUNT(*) FROM provider_jobs "
                    "WHERE status IN ('queued','running') AND audit_run_id = $1",
                    run_id,
                )
            if int(q or 0) == 0:
                stop_event.set()
                return
            await asyncio.sleep(0.05)

    stopper = asyncio.create_task(_drain_stopper())
    await run_pool(
        toolbox=None,
        app_pool=app_pool,
        n_workers=1,
        stop_event=stop_event,
        lease_seconds=300,
        heartbeat_tick_seconds=60.0,
        daily_cap_usd=Decimal("100.00"),
        per_provider_cap_usd=Decimal("1.50"),
        run_agent=_overcap_runner,
        idle_sleep_seconds=0.05,
        cap_pause_seconds=0.1,
        install_signal_handlers=False,
    )
    stopper.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await stopper

    async with app_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, lease_expires_at, worker_id, completed_at "
            "FROM provider_jobs WHERE audit_run_id = $1",
            run_id,
        )
    assert row is not None, "job row must still exist"
    assert row["status"] == "cost_exceeded", (
        f"cost-cap halt must leave status='cost_exceeded'; got {row['status']!r}"
    )
    assert row["lease_expires_at"] is None, (
        f"Cost-exceeded path must NULL lease_expires_at; got {row['lease_expires_at']!r}"
    )
    assert row["worker_id"] is None, (
        f"Cost-exceeded path must NULL worker_id; got {row['worker_id']!r}"
    )
    assert row["completed_at"] is not None, "Cost-exceeded path must stamp completed_at"


async def test_done_path_also_clears_lease_and_worker(
    app_pool: asyncpg.Pool,
) -> None:
    """Happy path must still clear lease + worker after terminal cleanup changes.

    The cleanup fix collapses both terminal branches onto one helper
    (`_mark_provider_job_terminal`); this test pins that the happy
    path didn't regress when we changed from `queue_ops.mark_done` to
    the new helper.
    """
    from audit_agents.pipeline.pool import run_pool

    from .conftest import make_mock_runner

    rut = "bb22222222-2"
    run_id = uuid.uuid4()
    await enqueue_fixture_jobs(app_pool, ruts=[rut], run_id=run_id)

    rut_outputs = {rut: canned_outputs(rut)}
    run_agent = make_mock_runner(rut_outputs=rut_outputs)

    stop_event = asyncio.Event()

    async def _drain_stopper() -> None:
        while True:
            async with app_pool.acquire() as conn:
                q = await conn.fetchval(
                    "SELECT COUNT(*) FROM provider_jobs "
                    "WHERE status IN ('queued','running') AND audit_run_id = $1",
                    run_id,
                )
            if int(q or 0) == 0:
                stop_event.set()
                return
            await asyncio.sleep(0.05)

    stopper = asyncio.create_task(_drain_stopper())
    await run_pool(
        toolbox=None,
        app_pool=app_pool,
        n_workers=1,
        stop_event=stop_event,
        lease_seconds=300,
        heartbeat_tick_seconds=60.0,
        daily_cap_usd=Decimal("1.50"),
        per_provider_cap_usd=Decimal("1.50"),
        run_agent=run_agent,
        idle_sleep_seconds=0.05,
        cap_pause_seconds=0.1,
        install_signal_handlers=False,
    )
    stopper.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await stopper

    async with app_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, lease_expires_at, worker_id, completed_at "
            "FROM provider_jobs WHERE audit_run_id = $1",
            run_id,
        )
    assert row is not None
    assert row["status"] == "done"
    assert row["lease_expires_at"] is None
    assert row["worker_id"] is None
    assert row["completed_at"] is not None
