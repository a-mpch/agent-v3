"""Kill -9 mid-pipeline recovery.

Scenario: a worker claims a job, finishes stage 1 (orders) cleanly,
then is `kill -9`d mid-stage-2 before `mark_failed_or_retry` can fire.
The lease eventually expires (we simulate "time passing" by setting
`lease_expires_at = now() - interval '1 minute'`). A second worker
dequeues the same row, skips the already-checkpointed stage 1, runs
stages 2-5, and writes a single `audit_results` row.

End-state assertions:
  * `provider_jobs.attempts == 2` (one claim per worker)
  * `pipeline_state` has rows for every stage that completed — stage 1
    from the pre-kill run, stages 2-5 from the recovery run
  * NO pipeline_state row exists for stages 2-5 BEFORE recovery (we
    snapshot the set right after the abrupt cancel)
  * `provider_jobs.status == 'done'`
  * one `audit_results` row, severity != UNDETERMINED
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from decimal import Decimal

import asyncpg

from .conftest import make_mock_runner


async def test_kill_minus_9_reuses_checkpointed_stage(app_pool: asyncpg.Pool, app_dsn: str) -> None:
    """Simulate abrupt worker death mid-stage-2; recovery worker finishes the job."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.queue import ops as queue_ops
    from audit_agents.schemas import ProviderJob as SchemaProviderJob

    rut = "77777777-7"
    run_id = uuid.uuid4()
    async with app_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority)
            VALUES ($1, $2, $3, $4)
            RETURNING id
            """,
            run_id,
            rut,
            2025,
            5,
        )
        assert row is not None
        jid = int(row["id"])

    # Worker 1 — dequeues and BEGINS the pipeline.
    claimed = await queue_ops.dequeue(app_pool, worker_id="worker-dying", lease_seconds=300)
    assert claimed is not None
    assert claimed.job_id == jid
    assert claimed.attempts == 1

    # Run the pipeline under a mock runner that sleeps inside stage 2 (ubo).
    # We cancel the pipeline TASK while ubo is sleeping — stage 1 will have
    # been checkpointed, stages 2-5 will NOT.
    runner = make_mock_runner(
        slow_stage="ubo_researcher",
        slow_delay_seconds=5.0,  # long enough to cancel mid-sleep
        rut=rut,
    )
    schema_job = SchemaProviderJob(
        job_id=claimed.job_id,
        audit_run_id=claimed.audit_run_id,
        supplier_rut=claimed.supplier_rut,
        fiscal_year=claimed.fiscal_year,
        priority=claimed.priority,
    )

    # We need our own connection here — cancelling a task mid-`fetchrow`
    # puts the asyncpg connection in a bad state, so we don't return it
    # to the pool. Open a dedicated connection we can drop on the floor.
    orphan_conn = await asyncpg.connect(dsn=app_dsn)
    pipeline_task = asyncio.create_task(
        run_provider_pipeline(
            toolbox=None,
            job=schema_job,
            cap_usd=Decimal("1.50"),
            db=orphan_conn,
            run_agent=runner,
        )
    )
    # Wait long enough for stage 1 to checkpoint, then cancel mid-stage-2.
    await asyncio.sleep(0.6)
    pipeline_task.cancel()
    # Mid-stage abrupt death — NO mark_failed, NO mark_done. Suppress
    # everything so the test's own flow continues (asyncio.CancelledError
    # + any asyncpg exception from the dropped connection).
    with contextlib.suppress(BaseException):
        await pipeline_task
    # Don't close the orphan connection cleanly — simulate a SIGKILL that
    # drops the TCP socket. (`orphan_conn.terminate()` is the closest
    # asyncpg equivalent to kill -9 at the connection level.)
    orphan_conn.terminate()

    # Snapshot pipeline_state: stage 1 must be present, stages 2-5 must not.
    async with app_pool.acquire() as conn:
        stages_before = {
            r["stage_name"]
            for r in await conn.fetch(
                "SELECT stage_name FROM pipeline_state WHERE job_id = $1", jid
            )
        }
        attempts_before = await conn.fetchval(
            "SELECT attempts FROM provider_jobs WHERE id = $1", jid
        )
    assert "orders" in stages_before, f"stage 1 must have checkpointed; got {stages_before}"
    assert "ubo" not in stages_before, (
        f"stage 2 must NOT have checkpointed (killed mid-stage); got {stages_before}"
    )
    assert int(attempts_before) == 1

    # Simulate lease expiry — "time passed".
    async with app_pool.acquire() as conn:
        await conn.execute(
            "UPDATE provider_jobs SET lease_expires_at = now() - interval '1 minute' WHERE id = $1",
            jid,
        )

    # Worker 2 — recovers the stale-lease row and finishes the pipeline.
    fast_runner = make_mock_runner(rut=rut)  # no slow stage this time
    claimed2 = await queue_ops.dequeue(app_pool, worker_id="worker-recovery", lease_seconds=300)
    assert claimed2 is not None
    assert claimed2.job_id == jid, "recovery worker must pick the same job"
    assert claimed2.attempts == 2, (
        f"attempts must be 2 after recovery dequeue; got {claimed2.attempts}"
    )

    schema_job2 = SchemaProviderJob(
        job_id=claimed2.job_id,
        audit_run_id=claimed2.audit_run_id,
        supplier_rut=claimed2.supplier_rut,
        fiscal_year=claimed2.fiscal_year,
        priority=claimed2.priority,
    )
    async with app_pool.acquire() as conn:
        await run_provider_pipeline(
            toolbox=None,
            job=schema_job2,
            cap_usd=Decimal("1.50"),
            db=conn,
            run_agent=fast_runner,
        )
    await queue_ops.mark_done(app_pool, jid)

    # End-state assertions.
    async with app_pool.acquire() as conn:
        attempts_after = await conn.fetchval(
            "SELECT attempts FROM provider_jobs WHERE id = $1", jid
        )
        status_after = await conn.fetchval("SELECT status FROM provider_jobs WHERE id = $1", jid)
        stages_after = {
            r["stage_name"]
            for r in await conn.fetch(
                "SELECT stage_name FROM pipeline_state WHERE job_id = $1", jid
            )
        }
        audit_rows = await conn.fetch(
            "SELECT aggregate_severity FROM audit_results "
            "WHERE audit_run_id = $1 AND supplier_rut = $2 AND fiscal_year = $3",
            run_id,
            rut,
            2025,
        )
    assert int(attempts_after) == 2, f"final attempts must be 2; got {attempts_after}"
    assert status_after == "done", f"final status must be 'done'; got {status_after}"
    assert stages_after == {"orders", "ubo", "dipres", "council", "summarizer"}, (
        f"after recovery all 5 stages must be checkpointed; got {stages_after}"
    )
    assert len(audit_rows) == 1, f"expected 1 audit_results row; got {len(audit_rows)}"
    assert audit_rows[0]["aggregate_severity"] != "UNDETERMINED"
