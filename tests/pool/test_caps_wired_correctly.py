"""Per-provider cap MUST flow separately from the daily cap.

Pre-fix: `pipeline.pool.run_pool` took a single `cap_usd` parameter and
forwarded it to `run_provider_pipeline` as the per-provider cap. The
CLI hardcoded `Decimal("100.00")` (the daily cap default) and passed
that through, so the `$1.50` per-provider cap was silently
overridden — every pipeline ran as if the per-provider cap was $100.

Post-fix: `run_pool` takes both `daily_cap_usd` (gates the dequeue
path against `harness_meters.daily_usd_spent`) and
`per_provider_cap_usd` (forwarded to `run_provider_pipeline` for the
cost-cap halt). The CLI reads both from
`Settings().daily_cap_usd` and `Settings().per_provider_cap_usd`.

This test exercises the DI seam by injecting a spy `run_provider_pipeline_fn`
and asserting that the `cap_usd=` kwarg it receives is the per-provider
value, NOT the daily value.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from decimal import Decimal
from typing import Any

import asyncpg

from .conftest import canned_outputs, enqueue_fixture_jobs, make_mock_runner


async def test_run_pool_forwards_per_provider_cap_not_daily_cap(
    app_pool: asyncpg.Pool,
) -> None:
    """The spy on `run_provider_pipeline` must see `cap_usd=per_provider_cap_usd`."""
    from audit_agents.pipeline.pool import run_pool
    from audit_agents.schemas import AuditResultRow, PipelineResult, Severity

    rut = "91111111-1"
    run_id = uuid.uuid4()
    await enqueue_fixture_jobs(app_pool, ruts=[rut], run_id=run_id)

    rut_outputs = {rut: canned_outputs(rut)}
    run_agent = make_mock_runner(rut_outputs=rut_outputs)

    observed_caps: list[Decimal] = []

    async def _spy_run_provider_pipeline(
        *,
        toolbox: Any,
        job: Any,
        cap_usd: Decimal,
        db: Any,
        run_agent: Any,
        heartbeat_pool: Any = None,
        heartbeat_tick_seconds: float = 60.0,
        heartbeat_lease_seconds: int = 900,
    ) -> PipelineResult:
        """Record the `cap_usd` kwarg and return a minimal success payload."""
        observed_caps.append(cap_usd)
        audit_row = AuditResultRow(
            audit_run_id=job.audit_run_id,
            supplier_rut=job.supplier_rut,
            fiscal_year=job.fiscal_year,
            aggregate_severity=Severity.LOW,
            total_dollars=Decimal("0.01"),
            note=None,
        )
        return PipelineResult(
            audit_result=audit_row,
            stages_completed=["orders", "ubo", "dipres", "council", "summarizer"],
            total_dollars=Decimal("0.01"),
            halted_at_stage=None,
        )

    stop_event = asyncio.Event()

    async def _drain_stopper() -> None:
        # Stop as soon as the spy has recorded at least one call.
        while not observed_caps:
            await asyncio.sleep(0.05)
        stop_event.set()

    stopper = asyncio.create_task(_drain_stopper())
    # Use DELIBERATELY DIFFERENT values so a pre-fix regression (both
    # caps treated as one) is immediately visible — the spy sees $100
    # instead of the expected $1.50.
    daily_cap = Decimal("100.00")
    per_provider_cap = Decimal("1.50")

    await run_pool(
        toolbox=None,
        app_pool=app_pool,
        n_workers=1,
        stop_event=stop_event,
        lease_seconds=300,
        heartbeat_tick_seconds=60.0,
        daily_cap_usd=daily_cap,
        per_provider_cap_usd=per_provider_cap,
        run_agent=run_agent,
        run_provider_pipeline_fn=_spy_run_provider_pipeline,
        idle_sleep_seconds=0.05,
        cap_pause_seconds=0.1,
        install_signal_handlers=False,
    )
    stopper.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await stopper

    assert observed_caps, "spy must have been called at least once"
    assert observed_caps[0] == per_provider_cap, (
        f"cap separation regression: run_provider_pipeline received cap_usd={observed_caps[0]}, "
        f"expected per_provider_cap_usd={per_provider_cap}. "
        f"Pre-fix, the pool forwarded the daily cap ({daily_cap}) by mistake."
    )
    # Explicit: NOT the daily cap.
    assert observed_caps[0] != daily_cap, (
        f"cap separation regression: run_provider_pipeline received the daily cap "
        f"({daily_cap}) instead of the per-provider cap. The two values "
        f"must NEVER be conflated."
    )


def test_cli_run_start_reads_both_caps_from_settings() -> None:
    """The CLI `_run_start` helper must read both caps from `Settings`.

    We inspect the source (AST-free string scan is good enough for a
    canary) to confirm that `daily_cap_usd` and `per_provider_cap_usd`
    are both referenced on `settings.*` paths. This guards against a
    future rebase that silently reintroduces a hardcoded `Decimal("...")`.
    """
    import inspect

    from audit_agents.cli import _run_start

    src = inspect.getsource(_run_start)
    assert "settings.daily_cap_usd" in src, (
        "cap separation regression: _run_start must pass settings.daily_cap_usd to run_pool"
    )
    assert "settings.per_provider_cap_usd" in src, (
        "cap separation regression: _run_start must pass settings.per_provider_cap_usd to run_pool"
    )
    assert "daily_cap_usd=settings.daily_cap_usd" in src, (
        "cap separation regression: daily_cap_usd kwarg must bind to settings.daily_cap_usd"
    )
    assert "per_provider_cap_usd=settings.per_provider_cap_usd" in src, (
        "cap separation regression: per_provider_cap_usd kwarg must bind to settings"
    )
