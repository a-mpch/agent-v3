"""Worker pool drains queued jobs cleanly.

Spawn N=2 workers against 4 enqueued fixture jobs. Every job must
reach `status='done'` within 60s, with zero rows stranded in
`queued` / `running`.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from decimal import Decimal

import asyncpg

from .conftest import canned_outputs, enqueue_fixture_jobs, make_mock_runner


async def test_two_workers_drain_four_jobs_within_60s(app_pool: asyncpg.Pool) -> None:
    from audit_agents.pipeline.pool import run_pool

    ruts = ["11111111-1", "22222222-2", "33333333-3", "44444444-4"]
    run_id = uuid.uuid4()
    await enqueue_fixture_jobs(app_pool, ruts=ruts, run_id=run_id)

    # Per-rut canned outputs so the mock runner can pick the right fixture.
    rut_outputs = {r: canned_outputs(r) for r in ruts}
    run_agent = make_mock_runner(stage_delay_seconds=0.0, rut_outputs=rut_outputs)

    stop_event = asyncio.Event()
    start = time.monotonic()

    async def _stop_when_empty() -> None:
        # Poll until the queue is fully drained, then signal stop.
        while True:
            async with app_pool.acquire() as conn:
                remaining = await conn.fetchval(
                    "SELECT COUNT(*) FROM provider_jobs WHERE status IN ('queued','running')"
                )
            if int(remaining or 0) == 0:
                stop_event.set()
                return
            await asyncio.sleep(0.5)

    stopper = asyncio.create_task(_stop_when_empty())

    stats = await run_pool(
        toolbox=None,
        app_pool=app_pool,
        n_workers=2,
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

    elapsed = time.monotonic() - start
    assert elapsed < 60.0, f"drain took {elapsed:.1f}s; expected < 60s"

    # Every job must now be `done`; no orphans left in queued/running.
    async with app_pool.acquire() as conn:
        done_count = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs WHERE status = 'done' AND audit_run_id = $1",
            run_id,
        )
        non_terminal_count = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs "
            "WHERE status IN ('queued','running') AND audit_run_id = $1",
            run_id,
        )
    assert int(done_count) == 4, f"expected 4 done; got {done_count}"
    assert int(non_terminal_count) == 0, f"expected 0 queued/running; got {non_terminal_count}"

    # At least 4 jobs were processed across the two workers.
    assert isinstance(stats, object)
    assert getattr(stats, "jobs_processed", 0) >= 4


async def test_pool_stats_report_per_worker_counts(app_pool: asyncpg.Pool) -> None:
    from audit_agents.pipeline.pool import PoolStats, run_pool

    ruts = ["aa11111111-1", "bb22222222-2"]
    await enqueue_fixture_jobs(app_pool, ruts=ruts)

    rut_outputs = {r: canned_outputs(r) for r in ruts}
    run_agent = make_mock_runner(rut_outputs=rut_outputs)

    stop_event = asyncio.Event()

    async def _stop_when_empty() -> None:
        while True:
            async with app_pool.acquire() as conn:
                remaining = await conn.fetchval(
                    "SELECT COUNT(*) FROM provider_jobs WHERE status IN ('queued','running')"
                )
            if int(remaining or 0) == 0:
                stop_event.set()
                return
            await asyncio.sleep(0.1)

    stopper = asyncio.create_task(_stop_when_empty())

    stats = await run_pool(
        toolbox=None,
        app_pool=app_pool,
        n_workers=2,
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

    assert isinstance(stats, PoolStats)
    assert stats.jobs_processed == 2
    assert stats.jobs_failed == 0
