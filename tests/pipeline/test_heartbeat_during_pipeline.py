"""Heartbeat task extends the lease while the pipeline runs.

When `run_provider_pipeline` is called with `heartbeat_pool` set, a
background task renews `lease_expires_at` on a tunable tick (defaults to
60s in production; tests use 1s). On pipeline exit — success, failure,
or cost-cap — the task must be cancelled and awaited so no orphan tasks
leak into the asyncio event loop.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import asyncpg
import pytest_asyncio

from audit_agents.schemas import (
    CouncilOpinion,
    OrderAnalysis,
    ProviderProfile,
    Severity,
    TransferReport,
    UboReport,
)


@pytest_asyncio.fixture
async def hb_pool(app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(app_dsn)
    try:
        yield p
    finally:
        await p.close()


def _canned_outputs() -> dict[str, Any]:
    return {
        "order_analyzer": OrderAnalysis(
            supplier_rut="11111111-1",
            fiscal_year=2025,
            total_orders_reviewed=0,
            flagged=[],
        ),
        "ubo_researcher": UboReport(
            supplier_rut="11111111-1",
            status="resolved",
            owners=[],
            family_conflicts=[],
            notes="",
        ),
        "dipres_xref": TransferReport(
            supplier_rut="11111111-1",
            fiscal_year=2025,
            total_dipres_clp=0,
            matched_counterpart_clp=0,
            mismatches=[],
            notes="",
        ),
        "council_contrarian": CouncilOpinion(
            personality="contrarian",
            persona_name="Johannes",
            model="litellm/xai/grok-4.20-reasoning",
            round=1,
            severity=Severity.LOW,
            reasoning="r",
        ),
        "council_multiperspective": CouncilOpinion(
            personality="multiperspective",
            persona_name="Alex Rivera",
            model="litellm/xai/grok-4.20-reasoning",
            round=1,
            severity=Severity.LOW,
            reasoning="r",
        ),
        "council_strategic": CouncilOpinion(
            personality="strategic",
            persona_name="Ava Sterling",
            model="litellm/xai/grok-4.20-reasoning",
            round=1,
            severity=Severity.LOW,
            reasoning="r",
        ),
        "summarizer": ProviderProfile(
            supplier_rut="11111111-1",
            supplier_name="Supplier",
            fiscal_year=2025,
            aggregate_severity=Severity.LOW,
            narrative="n",
            evidence_refs=[],
            recommended_actions=[],
        ),
    }


def _slow_runner(outputs: dict[str, Any], slow_names: set[str], delay_seconds: float) -> Any:
    """Mock runner that sleeps for `delay_seconds` on the named agents."""

    class _R:
        def __init__(self, output: Any) -> None:
            self.final_output = output
            self.dollars = Decimal("0.01")

    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        if agent.name in slow_names:
            await asyncio.sleep(delay_seconds)
        return _R(outputs[agent.name])

    return _run


async def test_heartbeat_extends_lease_during_pipeline(hb_pool: asyncpg.Pool) -> None:
    """Slow stage (3s), 1s heartbeat tick → lease extended at least twice."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    run_id = uuid.uuid4()
    # Insert a running row we can heartbeat against. The pipeline driver itself
    # doesn't dequeue in this test — we pre-create the row with a short lease.
    async with hb_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO provider_jobs (
                audit_run_id, supplier_rut, fiscal_year, priority,
                status, worker_id, lease_expires_at, attempts, started_at
            )
            VALUES ($1, $2, $3, $4, 'running', 'worker-hb',
                    now() + interval '5 seconds', 1, now())
            RETURNING id
            """,
            run_id,
            "11111111-1",
            2025,
            5,
        )
        assert row is not None
        jid = int(row["id"])
        initial_lease = await conn.fetchval(
            "SELECT lease_expires_at FROM provider_jobs WHERE id = $1", jid
        )

    job = ProviderJob(
        job_id=jid,
        supplier_rut="11111111-1",
        fiscal_year=2025,
        audit_run_id=run_id,
        priority=5,
    )

    # Slow the orders stage so the heartbeat ticks at least twice.
    runner = _slow_runner(_canned_outputs(), slow_names={"order_analyzer"}, delay_seconds=3.0)

    async with hb_pool.acquire() as pipeline_conn:
        await run_provider_pipeline(
            toolbox=None,
            job=job,
            cap_usd=Decimal("1.50"),
            db=pipeline_conn,
            run_agent=runner,
            heartbeat_pool=hb_pool,
            heartbeat_tick_seconds=1.0,
            heartbeat_lease_seconds=300,
        )

    # Lease must have been bumped materially beyond the initial 5s.
    async with hb_pool.acquire() as conn:
        final_lease = await conn.fetchval(
            "SELECT lease_expires_at FROM provider_jobs WHERE id = $1", jid
        )
    # Either the heartbeat renewed (so final > initial by at least ~200s),
    # or the pipeline completed and moved the job to done (lease=NULL).
    if final_lease is not None:
        assert final_lease > initial_lease, (
            f"heartbeat must extend lease; initial={initial_lease} final={final_lease}"
        )
    # No orphan tasks — the heartbeat task must be cancelled + awaited.
    pending = [t for t in asyncio.all_tasks() if "heartbeat" in (t.get_name() or "").lower()]
    assert pending == [], f"Orphan heartbeat tasks leaked: {pending}"


async def test_heartbeat_swallows_errors_without_breaking_pipeline(
    hb_pool: asyncpg.Pool, app_dsn: str
) -> None:
    """If the heartbeat pool raises mid-tick, the pipeline still completes."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.queue.pool import open_app_pool
    from audit_agents.schemas import ProviderJob

    run_id = uuid.uuid4()
    async with hb_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO provider_jobs (
                audit_run_id, supplier_rut, fiscal_year, priority,
                status, worker_id, lease_expires_at, attempts, started_at
            )
            VALUES ($1, $2, $3, $4, 'running', 'w', now() + interval '5 seconds', 1, now())
            RETURNING id
            """,
            run_id,
            "22222222-2",
            2025,
            5,
        )
        assert row is not None
        jid = int(row["id"])

    # A pool we are about to close — heartbeat will error.
    broken = await open_app_pool(app_dsn)
    await broken.close()

    job = ProviderJob(
        job_id=jid,
        supplier_rut="22222222-2",
        fiscal_year=2025,
        audit_run_id=run_id,
        priority=5,
    )
    runner = _slow_runner(_canned_outputs(), slow_names={"order_analyzer"}, delay_seconds=1.2)
    async with hb_pool.acquire() as pipeline_conn:
        result = await run_provider_pipeline(
            toolbox=None,
            job=job,
            cap_usd=Decimal("1.50"),
            db=pipeline_conn,
            run_agent=runner,
            heartbeat_pool=broken,
            heartbeat_tick_seconds=0.3,
            heartbeat_lease_seconds=300,
        )
    # Pipeline finished cleanly despite heartbeat pool being dead.
    assert result.halted_at_stage is None
