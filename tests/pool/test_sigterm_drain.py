"""SIGTERM drains cleanly.

SIGTERM sets the `stop` event. Workers stop dequeuing, finish their current
pipeline (or persist its checkpoint and reset job to `queued`), close pools,
and exit. This test drives the same behaviour via `stop_event.set()` directly.
After the pool exits, we assert:

  * no orphan `status='running'` rows with unexpired leases remain
  * any unstarted queued jobs are still `queued` and will be picked
    up on restart
"""

from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal

import asyncpg

from .conftest import canned_outputs, enqueue_fixture_jobs, make_mock_runner


async def test_sigterm_mid_pipeline_leaves_no_orphan_running_rows(
    app_pool: asyncpg.Pool,
) -> None:
    from audit_agents.pipeline.pool import run_pool

    ruts = ["51111111-1", "62222222-2", "73333333-3", "84444444-4"]
    ids = await enqueue_fixture_jobs(app_pool, ruts=ruts)
    assert len(ids) == 4

    # Slow order_analyzer so the stop_event fires while stage 1 is running.
    rut_outputs = {r: canned_outputs(r) for r in ruts}
    run_agent = make_mock_runner(
        rut_outputs=rut_outputs,
        slow_stage="order_analyzer",
        slow_delay_seconds=1.2,
    )

    stop_event = asyncio.Event()

    async def _trip_stop_after_brief_window() -> None:
        # Give workers time to claim jobs and start stage 1 (slow), then trip.
        await asyncio.sleep(0.4)
        stop_event.set()

    tripper = asyncio.create_task(_trip_stop_after_brief_window())

    await run_pool(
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
    tripper.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await tripper

    # No orphan `running` rows with future leases: either the job finished
    # (status='done') before the stop, or the pipeline was allowed to
    # complete / lease expired (but we assert no ACTIVE running+lease pair).
    async with app_pool.acquire() as conn:
        orphan_count = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs "
            "WHERE status = 'running' AND lease_expires_at > now()"
        )
        done_count = await conn.fetchval("SELECT COUNT(*) FROM provider_jobs WHERE status = 'done'")
        queued_count = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs WHERE status = 'queued'"
        )
    assert int(orphan_count) == 0, (
        f"SIGTERM drain must leave no orphan running rows with unexpired leases; got {orphan_count}"
    )
    # Whatever isn't done must be queued — either never started or
    # checkpointed and returned to queue.
    assert int(done_count) + int(queued_count) >= 4, (
        f"all 4 jobs accounted for: done={done_count}, queued={queued_count}"
    )
