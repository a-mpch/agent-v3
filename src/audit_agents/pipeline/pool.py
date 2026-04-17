"""Worker pool + supervisor.

`run_pool` spawns `n_workers` long-running worker coroutines against the
shared `provider_jobs` queue. Each worker loops:

    1. If `harness_meters.daily_usd_spent >= cap_usd` → sleep briefly
       and retry. In-flight work continues, but no new jobs are dequeued.
    2. Dequeue a row (`queue.ops.dequeue`). On empty, sleep briefly.
    3. Drive `run_provider_pipeline` with a connection acquired from
       the same app pool. The pipeline writes checkpoints + the final
       `audit_results` row itself; we only need to call `mark_done` on
       terminal success or `mark_failed_or_retry` on crash.
    4. Update `harness_meters.daily_usd_spent` with the pipeline's
       total dollar cost.

Signal handlers — SIGTERM and SIGINT — install on the running loop
via `loop.add_signal_handler` (NOT `signal.signal`; the latter
interacts badly with asyncio). Both set the same `stop_event`. The
supervisor then waits up to 30s for workers to finish their current
pipeline; past that, surviving tasks are cancelled and `os._exit(1)`
is invoked so the supervisor (systemd / launchd) restarts us.

Preserved guarantees:
  * Stage idempotency / single-row UPSERT: unchanged; the
     runner owns them.
  * Deterministic council aggregation: unchanged.
  * Read-only upstream: this pool is app-owned writes only.
  * DeQuienes singleton bucket: the pool never instantiates a
     TokenBucket; connector tools resolve theirs via the Toolbox.
  * Per-supplier serialization: held by `queue.ops.dequeue`'s
     advisory-lock predicate; unchanged.
  * Coordinate-only logs: worker logs carry job_id / worker_id /
     supplier_rut; no raw financial amounts.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

import asyncpg

from audit_agents.obs import metrics as obs_metrics
from audit_agents.pipeline.runner import run_provider_pipeline
from audit_agents.queue import ops as queue_ops
from audit_agents.schemas import ProviderJob as SchemaProviderJob

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Small integer-only counter for the busy-workers gauge. Keeping it here rather
# than inside obs.metrics keeps the metrics module stateless
# w.r.t. the pool's internal concurrency; the gauge itself is what observers
# scrape, and this integer is the single source of truth we push into it.
# ---------------------------------------------------------------------------


_busy_workers: int = 0


def _bump_busy(delta: int) -> int:
    """Adjust the busy-worker tally by `delta`, return new value.

    Called from sync context inside `contextlib.suppress` — we use a
    module-level int rather than an asyncio lock because the GIL
    guarantees an atomic `int += int` in CPython and we are only called
    from a single event loop.
    """
    global _busy_workers
    _busy_workers = max(0, _busy_workers + delta)
    return _busy_workers


# ---------------------------------------------------------------------------
# Protocols / DTOs.
# ---------------------------------------------------------------------------


class _RunAgent(Protocol):
    async def __call__(self, agent: Any, prompt: str, **kwargs: Any) -> Any:  # pragma: no cover
        ...


@dataclass
class PoolStats:
    """Summary of a pool run.

    `jobs_processed` counts terminal successes (including cost-exceeded —
    a cost halt is a normal terminal, not a failure).
    `jobs_failed` counts crashes that hit `mark_failed_or_retry`; a
    retry and a terminal fail both increment this once.
    """

    jobs_processed: int = 0
    jobs_failed: int = 0
    jobs_cost_exceeded: int = 0
    per_worker: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# harness_meters helpers.
# ---------------------------------------------------------------------------


# Terminal-state helper. Both the happy path ('done') and the
# cost-cap halt path ('cost_exceeded') MUST null lease_expires_at +
# worker_id and stamp completed_at. Pre-fix, only the happy path cleared
# lease/worker (via `queue.ops.mark_done`); the cost-cap path left a
# stale lease + worker_id on the row, so an auditor querying for
# "orphaned leases" surfaced false positives, and the dequeue
# stale-lease predicate (`lease_expires_at < now()`) could eventually
# revive a terminal cost_exceeded row once the clock rolled past the
# stale lease. This helper collapses both paths into one single-row
# UPDATE that also stamps completed_at.
_MARK_TERMINAL_SQL = """
UPDATE provider_jobs
   SET status           = $2,
       completed_at     = now(),
       lease_expires_at = NULL,
       worker_id        = NULL
 WHERE id = $1;
"""


async def _mark_provider_job_terminal(
    app_pool: asyncpg.Pool,
    job_id: int,
    status: str,
) -> None:
    """UPDATE provider_jobs to a terminal status and nullify lease state.

    Legal `status` values: 'done' | 'cost_exceeded' | 'failed'. Caller
    is responsible for passing a valid terminal state; the SQL itself
    accepts any string (the column CHECK constraint in the migration
    is the gate).
    """
    async with app_pool.acquire() as conn:
        await conn.execute(_MARK_TERMINAL_SQL, job_id, status)


_DAILY_METER_NAME = "daily_usd_spent"

_DAILY_METER_SELECT = """
SELECT value FROM harness_meters
WHERE metric_name = $1 AND metric_date = $2;
"""

_DAILY_METER_UPSERT = """
INSERT INTO harness_meters (metric_name, metric_date, value)
VALUES ($1, $2, $3)
ON CONFLICT (metric_name, metric_date)
DO UPDATE SET value = harness_meters.value + EXCLUDED.value,
              updated_at = now();
"""


async def daily_cap_reached(
    app_pool: asyncpg.Pool,
    *,
    cap_usd: Decimal,
    today: date | None = None,
) -> bool:
    """Return True iff today's `daily_usd_spent` meter >= `cap_usd`.

    Missing-row → False (day hasn't spent anything yet). We query on
    `metric_date = <today>` so the cap rolls over naturally at UTC
    midnight.
    """
    bucket = today if today is not None else date.today()
    async with app_pool.acquire() as conn:
        raw = await conn.fetchval(_DAILY_METER_SELECT, _DAILY_METER_NAME, bucket)
    if raw is None:
        return False
    return Decimal(str(raw)) >= cap_usd


async def increment_daily_usd(
    app_pool: asyncpg.Pool,
    amount: Decimal,
    *,
    today: date | None = None,
) -> None:
    """UPSERT today's `daily_usd_spent` by `amount`.

    First call in a day creates the row; subsequent calls add to the
    existing `value`. Negative amounts are tolerated by the SQL but
    never emitted by the worker — pipeline dollars are always >= 0.

    After the UPSERT lands we reflect the new running total on the
    `audit_agents_daily_usd_spent` gauge so a Prometheus scrape sees the same
    number the SQL meter has. A SELECT round-trip here is acceptable because
    `increment_daily_usd` runs exactly once per pipeline completion (~ seconds
    to minutes apart).
    """
    bucket = today if today is not None else date.today()
    async with app_pool.acquire() as conn:
        await conn.execute(_DAILY_METER_UPSERT, _DAILY_METER_NAME, bucket, amount)
        raw = await conn.fetchval(_DAILY_METER_SELECT, _DAILY_METER_NAME, bucket)
    if raw is not None:
        with contextlib.suppress(Exception):
            obs_metrics.set_daily_usd_spent(Decimal(str(raw)))


# ---------------------------------------------------------------------------
# Signal handling.
# ---------------------------------------------------------------------------


def _install_signal_handlers(stop_event: asyncio.Event) -> list[int]:
    """Install SIGTERM/SIGINT handlers that set `stop_event`.

    Uses `loop.add_signal_handler` so the handler runs on the event loop
    thread and its `stop_event.set()` call is race-free with workers
    awaiting the same event. `signal.signal` would schedule the handler
    on whichever thread Python happens to deliver the signal to, which
    is unsafe for asyncio primitives.

    Returns the signals we actually installed (some platforms / contexts
    like non-main threads refuse; we skip those rather than crash).
    """
    loop = asyncio.get_running_loop()
    installed: list[int] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed.append(int(sig))
        except (NotImplementedError, ValueError, RuntimeError):
            # NotImplementedError — Windows. ValueError — not main thread.
            # RuntimeError — loop is shutting down. All three mean we
            # simply can't install the handler here; the caller-supplied
            # stop_event remains the source of truth.
            log.debug("pool.signal_handler_skip", extra={"sig": int(sig)})
    return installed


def _remove_signal_handlers(signals: list[int]) -> None:
    """Remove previously-installed handlers on clean shutdown."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for sig in signals:
        with contextlib.suppress(NotImplementedError, ValueError, RuntimeError):
            loop.remove_signal_handler(sig)


# ---------------------------------------------------------------------------
# Worker coroutine.
# ---------------------------------------------------------------------------


async def _worker_loop(
    *,
    wid: str,
    toolbox: Any,
    app_pool: asyncpg.Pool,
    stop_event: asyncio.Event,
    lease_seconds: int,
    heartbeat_tick_seconds: float,
    daily_cap_usd: Decimal,
    per_provider_cap_usd: Decimal,
    run_agent: _RunAgent,
    run_provider_pipeline_fn: Any,
    idle_sleep_seconds: float,
    cap_pause_seconds: float,
    stats: PoolStats,
) -> None:
    """One worker coroutine — dequeue, run pipeline, update meter.

    Two caps are intentionally separate. `daily_cap_usd` gates the dequeue path
    (when today's `daily_usd_spent` >= this value, no new job is
    claimed); `per_provider_cap_usd` forwards to `run_provider_pipeline`
    as the per-provider cap. Earlier revisions used a single `cap_usd` value
    for both, and the default `$100` daily cap was silently applied as the
    per-provider cap.
    """
    stats.per_worker.setdefault(wid, 0)
    while not stop_event.is_set():
        # Daily-budget gate — poll before attempting a dequeue. In-flight
        # jobs are untouched; only fresh dequeues pause.
        if await daily_cap_reached(app_pool, cap_usd=daily_cap_usd):
            log.debug("pool.daily_cap_reached", extra={"worker_id": wid})
            await _sleep_or_stop(stop_event, cap_pause_seconds)
            continue

        try:
            claimed = await queue_ops.dequeue(app_pool, worker_id=wid, lease_seconds=lease_seconds)
        except Exception:
            log.exception("pool.dequeue_failed", extra={"worker_id": wid})
            await _sleep_or_stop(stop_event, idle_sleep_seconds)
            continue

        if claimed is None:
            # Empty queue — back off briefly.
            await _sleep_or_stop(stop_event, idle_sleep_seconds)
            continue

        # One pipeline run.
        await _run_one_job(
            wid=wid,
            toolbox=toolbox,
            app_pool=app_pool,
            claimed=claimed,
            heartbeat_tick_seconds=heartbeat_tick_seconds,
            per_provider_cap_usd=per_provider_cap_usd,
            run_agent=run_agent,
            run_provider_pipeline_fn=run_provider_pipeline_fn,
            stats=stats,
        )


async def _run_one_job(
    *,
    wid: str,
    toolbox: Any,
    app_pool: asyncpg.Pool,
    claimed: queue_ops.ProviderJob,
    heartbeat_tick_seconds: float,
    per_provider_cap_usd: Decimal,
    run_agent: _RunAgent,
    run_provider_pipeline_fn: Any,
    stats: PoolStats,
) -> None:
    """Drive one dequeued job through the pipeline + mark terminal.

    The `cap_usd` forwarded to `run_provider_pipeline` is the per-provider
    value, NOT the daily cap. A pipeline run
    that hits this cap halts mid-stage with a partial audit_results row
    of severity `UNDETERMINED` (see `runner._halt_cost_cap`).
    """
    schema_job = SchemaProviderJob(
        job_id=claimed.job_id,
        audit_run_id=claimed.audit_run_id,
        supplier_rut=claimed.supplier_rut,
        fiscal_year=claimed.fiscal_year,
        priority=claimed.priority,
    )
    # Gauge the busy-worker count for the duration of this pipeline.
    with contextlib.suppress(Exception):
        obs_metrics.set_pool_workers_busy(_bump_busy(+1))
    try:
        async with app_pool.acquire() as conn:
            result = await run_provider_pipeline_fn(
                toolbox=toolbox,
                job=schema_job,
                cap_usd=per_provider_cap_usd,
                db=conn,
                run_agent=run_agent,
                heartbeat_pool=app_pool,
                heartbeat_tick_seconds=heartbeat_tick_seconds,
            )
    except Exception as exc:
        # Pipeline crashed — hand back to the queue (retry or fail).
        # The queue module decides retry vs fail based on attempt count.
        log.exception(
            "pool.pipeline_failed",
            extra={"worker_id": wid, "job_id": claimed.job_id},
        )
        try:
            outcome = await queue_ops.mark_failed_or_retry(
                app_pool, claimed.job_id, error_note=str(exc)[:500]
            )
            log.warning(
                "pool.pipeline_outcome",
                extra={
                    "worker_id": wid,
                    "job_id": claimed.job_id,
                    "outcome": outcome,
                },
            )
        except Exception:
            log.exception(
                "pool.mark_failed_or_retry_failed",
                extra={"worker_id": wid, "job_id": claimed.job_id},
            )
        stats.jobs_failed += 1
        with contextlib.suppress(Exception):
            obs_metrics.increment_job_failed()
            obs_metrics.set_pool_workers_busy(_bump_busy(-1))
        return

    # Success path. `run_provider_pipeline` already set the job's status
    # to 'done' (happy path) or 'cost_exceeded' (cap halt). In BOTH
    # cases we need to null `lease_expires_at` + `worker_id` and stamp
    # `completed_at`, otherwise a stale lease hangs around on the row
    # and the dequeue's stale-lease predicate can eventually revive a
    # terminal row. `_mark_provider_job_terminal` collapses the cleanup into
    # one single-row UPDATE.
    terminal_status = "done" if result.halted_at_stage is None else "cost_exceeded"
    with contextlib.suppress(Exception):
        await _mark_provider_job_terminal(app_pool, claimed.job_id, terminal_status)
    if result.halted_at_stage is None:
        stats.jobs_processed += 1
        with contextlib.suppress(Exception):
            obs_metrics.increment_job_completed("done")
    else:
        stats.jobs_cost_exceeded += 1
        stats.jobs_processed += 1
        with contextlib.suppress(Exception):
            obs_metrics.increment_job_completed("cost_exceeded")

    stats.per_worker[wid] = stats.per_worker.get(wid, 0) + 1

    # Update the daily meter. Exceptions here MUST NOT crash the worker;
    # the meter is observational, not load-bearing for correctness.
    with contextlib.suppress(Exception):
        await increment_daily_usd(app_pool, result.total_dollars)
    with contextlib.suppress(Exception):
        obs_metrics.set_pool_workers_busy(_bump_busy(-1))


async def _sleep_or_stop(stop_event: asyncio.Event, seconds: float) -> None:
    """Sleep `seconds`, or return early if `stop_event` fires first."""
    if seconds <= 0:
        return
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)


# ---------------------------------------------------------------------------
# Supervisor entrypoint.
# ---------------------------------------------------------------------------


_GRACEFUL_SHUTDOWN_SECONDS = 30.0


async def run_pool(
    toolbox: Any,
    app_pool: asyncpg.Pool,
    *,
    n_workers: int = 6,
    stop_event: asyncio.Event | None = None,
    lease_seconds: int = 300,
    heartbeat_tick_seconds: float = 60.0,
    daily_cap_usd: Decimal,
    per_provider_cap_usd: Decimal,
    run_agent: _RunAgent,
    run_provider_pipeline_fn: Any | None = None,
    idle_sleep_seconds: float = 1.0,
    cap_pause_seconds: float = 5.0,
    install_signal_handlers: bool = True,
    graceful_shutdown_seconds: float = _GRACEFUL_SHUTDOWN_SECONDS,
) -> PoolStats:
    """Spawn `n_workers` worker coroutines and supervise them.

    Parameters
    ----------
    toolbox
        Shared toolbox forwarded to the pipeline runner (agent
        factories consume it). Tests pass ``None`` because the mock
        runner dispatches by ``agent.name``.
    app_pool
        Write-capable asyncpg pool against the app DB.
    n_workers
        Number of worker coroutines. The DeQuienes 1 r/s limiter makes too
        many workers unhelpful.
    stop_event
        Supplied by callers that want to drive shutdown from their own
        loop (tests). When ``None``, a fresh event is created and
        installed as the signal-handler target.
    lease_seconds
        Per-job lease (`provider_jobs.lease_expires_at`). Default 300s.
    heartbeat_tick_seconds
        Lease-renewal tick from the runner's heartbeat task.
    daily_cap_usd
        Daily dollar cap. When `harness_meters.daily_usd_spent` >=
        this value, dequeue pauses. Distinct from `per_provider_cap_usd` —
        these two values flow separately.
    per_provider_cap_usd
        Per-provider dollar cap. Forwarded to `run_provider_pipeline` as its
        `cap_usd`. A pipeline run that
        crosses this cap halts mid-stage with an UNDETERMINED result.
    run_agent
        Dependency-injected pipeline runner (see `pipeline.runner`).
    run_provider_pipeline_fn
        Optional override for the pipeline driver itself. Defaults to
        `audit_agents.pipeline.runner.run_provider_pipeline`. Tests
        inject a spy to observe the exact `cap_usd` that the pool forwards into
        the pipeline.
    idle_sleep_seconds
        Back-off between empty dequeues.
    cap_pause_seconds
        Back-off between cap checks when the cap is tripped.
    install_signal_handlers
        When True, install SIGTERM/SIGINT → `stop_event.set()` via
        `loop.add_signal_handler`. Tests pass False so unit runs don't
        fight the pytest signal handlers.
    graceful_shutdown_seconds
        Wall-clock budget for workers to exit after `stop_event` fires.
        Past this, surviving workers are cancelled and the process
        invokes `os._exit(1)` so the external supervisor restarts us.
    """
    if stop_event is None:
        stop_event = asyncio.Event()

    if run_provider_pipeline_fn is None:
        run_provider_pipeline_fn = run_provider_pipeline

    installed_signals: list[int] = []
    if install_signal_handlers:
        installed_signals = _install_signal_handlers(stop_event)

    stats = PoolStats()
    worker_tasks: list[asyncio.Task[None]] = []
    for i in range(n_workers):
        wid = f"worker-{uuid.uuid4().hex[:8]}-{i}"
        t = asyncio.create_task(
            _worker_loop(
                wid=wid,
                toolbox=toolbox,
                app_pool=app_pool,
                stop_event=stop_event,
                lease_seconds=lease_seconds,
                heartbeat_tick_seconds=heartbeat_tick_seconds,
                daily_cap_usd=daily_cap_usd,
                per_provider_cap_usd=per_provider_cap_usd,
                run_agent=run_agent,
                run_provider_pipeline_fn=run_provider_pipeline_fn,
                idle_sleep_seconds=idle_sleep_seconds,
                cap_pause_seconds=cap_pause_seconds,
                stats=stats,
            ),
            name=wid,
        )
        worker_tasks.append(t)

    # Wait for stop_event. Workers loop on the same event and exit on
    # their next iteration — we don't cancel them here; that's only for
    # the hard-timeout path below.
    await stop_event.wait()

    # Graceful drain — workers finish their current pipeline and return.
    deadline = time.monotonic() + graceful_shutdown_seconds
    pending = [t for t in worker_tasks if not t.done()]
    while pending and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        done, pending_set = await asyncio.wait(
            pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
        )
        pending = [t for t in pending_set if not t.done()]
        del done  # completion surfaces any exception via task.result()

    # Hard shutdown — any worker still running past the 30s window gets
    # cancelled. If cancellation doesn't land cleanly we fall through to
    # os._exit(1) so the outer supervisor restarts.
    if pending:
        log.warning(
            "pool.graceful_timeout_exceeded",
            extra={"pending": len(pending), "budget_s": graceful_shutdown_seconds},
        )
        for t in pending:
            t.cancel()
        # Give cancellation a small window to propagate.
        await asyncio.wait(pending, timeout=1.0)
        # Surface any final exceptions without bubbling them up.
        for t in worker_tasks:
            if t.done() and not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.error("pool.worker_exception", exc_info=exc)
        # Signal-installed mode only — tests drive stop_event themselves
        # and should never hit os._exit (which would kill the test runner).
        if install_signal_handlers:
            _remove_signal_handlers(installed_signals)
            log.critical("pool.forcing_exit")
            os._exit(1)  # explicit last resort

    _remove_signal_handlers(installed_signals)
    # Surface any uncaught worker exceptions (without raising — the
    # supervisor caller inspects PoolStats).
    for t in worker_tasks:
        if t.done() and not t.cancelled():
            exc = t.exception()
            if exc is not None:
                log.error("pool.worker_exception", exc_info=exc)

    return stats


__all__ = [
    "PoolStats",
    "daily_cap_reached",
    "increment_daily_usd",
    "run_pool",
]
