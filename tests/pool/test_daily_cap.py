"""Daily-budget gate pauses dequeue without killing in-flight work.

When `harness_meters.daily_usd_spent` is at or above the configured daily cap,
workers must STOP calling `dequeue` (no new jobs started) but MUST NOT cancel
pipelines that are already running. This test drives the gate in two phases:

  1. Seed the meter past the cap. Enqueue a job. Run the pool briefly.
     The job must still be `queued` — the worker respected the gate.
  2. Reset the meter under the cap. Run the pool again. The same job
     must now complete (`done`).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from decimal import Decimal

import asyncpg

from .conftest import canned_outputs, enqueue_fixture_jobs, make_mock_runner


async def _set_daily_meter(pool: asyncpg.Pool, value: Decimal) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO harness_meters (metric_name, metric_date, value)
            VALUES ('daily_usd_spent', current_date, $1)
            ON CONFLICT (metric_name, metric_date)
            DO UPDATE SET value = EXCLUDED.value, updated_at = now()
            """,
            value,
        )


async def _get_daily_meter(pool: asyncpg.Pool) -> Decimal:
    async with pool.acquire() as conn:
        raw = await conn.fetchval(
            "SELECT value FROM harness_meters "
            "WHERE metric_name = 'daily_usd_spent' AND metric_date = current_date"
        )
    return Decimal("0") if raw is None else Decimal(str(raw))


async def test_daily_cap_pauses_dequeue(app_pool: asyncpg.Pool) -> None:
    from audit_agents.pipeline.pool import run_pool

    cap_usd = Decimal("100.00")
    await _set_daily_meter(app_pool, Decimal("100.00"))  # exactly at cap → paused

    ruts = ["91111111-1"]
    run_id = uuid.uuid4()
    await enqueue_fixture_jobs(app_pool, ruts=ruts, run_id=run_id)

    rut_outputs = {ruts[0]: canned_outputs(ruts[0])}
    run_agent = make_mock_runner(rut_outputs=rut_outputs)

    stop_event = asyncio.Event()

    async def _tripper() -> None:
        # Give the pool ~1s of wall clock; if it would dequeue, it already did.
        await asyncio.sleep(1.0)
        stop_event.set()

    tripper = asyncio.create_task(_tripper())
    await run_pool(
        toolbox=None,
        app_pool=app_pool,
        n_workers=1,
        stop_event=stop_event,
        lease_seconds=300,
        heartbeat_tick_seconds=60.0,
        daily_cap_usd=cap_usd,
        per_provider_cap_usd=Decimal("1.50"),
        run_agent=run_agent,
        idle_sleep_seconds=0.05,
        cap_pause_seconds=0.1,
        install_signal_handlers=False,
    )
    tripper.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await tripper

    # Worker must NOT have dequeued the job — cap was at/above 100.00.
    async with app_pool.acquire() as conn:
        status = await conn.fetchval(
            "SELECT status FROM provider_jobs WHERE audit_run_id = $1",
            run_id,
        )
    assert status == "queued", f"daily-cap gate must block dequeue; job status was {status}"

    # Meter drops under cap → dequeue resumes.
    await _set_daily_meter(app_pool, Decimal("50.00"))
    meter_before = await _get_daily_meter(app_pool)
    assert meter_before == Decimal("50.00")

    stop_event2 = asyncio.Event()

    async def _drain_stopper() -> None:
        while True:
            async with app_pool.acquire() as conn:
                q = await conn.fetchval(
                    "SELECT COUNT(*) FROM provider_jobs "
                    "WHERE status IN ('queued','running') AND audit_run_id = $1",
                    run_id,
                )
            if int(q or 0) == 0:
                stop_event2.set()
                return
            await asyncio.sleep(0.1)

    stopper = asyncio.create_task(_drain_stopper())
    await run_pool(
        toolbox=None,
        app_pool=app_pool,
        n_workers=1,
        stop_event=stop_event2,
        lease_seconds=300,
        heartbeat_tick_seconds=60.0,
        daily_cap_usd=cap_usd,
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
        status_after = await conn.fetchval(
            "SELECT status FROM provider_jobs WHERE audit_run_id = $1",
            run_id,
        )
    assert status_after == "done", f"after meter reset, job must drain to done; got {status_after}"

    # The worker incremented the meter by the pipeline's dollar cost.
    meter_after = await _get_daily_meter(app_pool)
    assert meter_after > meter_before, (
        f"harness_meters must have incremented by the job cost; "
        f"before={meter_before} after={meter_after}"
    )


async def test_daily_cap_reached_helper(app_pool: asyncpg.Pool) -> None:
    """Unit-level check on `daily_cap_reached` — the predicate this gate uses."""
    from audit_agents.pipeline.pool import daily_cap_reached

    # Empty meter → not reached.
    assert await daily_cap_reached(app_pool, cap_usd=Decimal("100.00")) is False

    # Seed at 99 → not reached.
    await _set_daily_meter(app_pool, Decimal("99.00"))
    assert await daily_cap_reached(app_pool, cap_usd=Decimal("100.00")) is False

    # At 100 → reached (>= is the SPEC shape).
    await _set_daily_meter(app_pool, Decimal("100.00"))
    assert await daily_cap_reached(app_pool, cap_usd=Decimal("100.00")) is True

    # Over → reached.
    await _set_daily_meter(app_pool, Decimal("101.00"))
    assert await daily_cap_reached(app_pool, cap_usd=Decimal("100.00")) is True


async def test_increment_daily_usd_upsert(app_pool: asyncpg.Pool) -> None:
    from audit_agents.pipeline.pool import increment_daily_usd

    # First increment creates the row.
    await increment_daily_usd(app_pool, Decimal("1.50"))
    assert await _get_daily_meter(app_pool) == Decimal("1.50")

    # Second increment adds to it.
    await increment_daily_usd(app_pool, Decimal("0.25"))
    assert await _get_daily_meter(app_pool) == Decimal("1.75")
