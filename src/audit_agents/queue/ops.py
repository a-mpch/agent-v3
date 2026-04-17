"""Postgres `SKIP LOCKED` queue operations.

Five operations on `provider_jobs`:

    enqueue               — bulk insert with idempotent UPSERT
    dequeue               — claim one row via SKIP LOCKED + advisory lock
    mark_done             — terminal, clear lease
    mark_failed_or_retry  — either back to queued (retry) or failed (give up)
    heartbeat_lease       — renew lease_expires_at on a running row

The `DEQUEUE_SQL` string is exported intentionally — `tests/queue/test_advisory_lock.py`
inspects it at module load to confirm the
`pg_try_advisory_xact_lock(hashtext(supplier_rut))` predicate remains inside
the UPDATE's WHERE clause so the lock releases on commit/rollback.

Rationale for the canonical CTE shape:

    WITH picked AS (
      SELECT id FROM provider_jobs
      WHERE status = 'queued' OR (status = 'running' AND lease_expires_at < now())
      ORDER BY priority, id
      FOR UPDATE SKIP LOCKED
      LIMIT 1
    )
    UPDATE provider_jobs AS pj
    SET ...
    FROM picked
    WHERE pj.id = picked.id
      AND pg_try_advisory_xact_lock(hashtext(pj.supplier_rut))
    RETURNING pj.*;

The advisory-lock predicate on the *outer* UPDATE (not the inner CTE)
is deliberate: when the try-lock fails, UPDATE filters the row out —
no row is marked running. In the next dequeue call the row is eligible
again once the holding worker's transaction ends. Placing the predicate
on the inner SELECT would interact badly with SKIP LOCKED's
transient-conflict semantics (see asyncpg/postgres mailing list thread
on interaction of advisory locks with SKIP LOCKED cursors).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import asyncpg

# ---------------------------------------------------------------------------
# Canonical dequeue SQL. Exported for advisory-lock inspection.
# ---------------------------------------------------------------------------


DEQUEUE_SQL = """
WITH picked AS (
    SELECT id FROM provider_jobs
    WHERE status = 'queued'
       OR (status = 'running' AND lease_expires_at < now())
    ORDER BY priority, id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE provider_jobs AS pj
SET status           = 'running',
    worker_id        = $1,
    lease_expires_at = now() + ($2::int * interval '1 second'),
    started_at       = COALESCE(pj.started_at, now()),
    attempts         = pj.attempts + 1
FROM picked
WHERE pj.id = picked.id
  AND pg_try_advisory_xact_lock(hashtext(pj.supplier_rut))
RETURNING pj.id,
          pj.audit_run_id,
          pj.supplier_rut,
          pj.fiscal_year,
          pj.priority,
          pj.status,
          pj.attempts,
          pj.lease_expires_at,
          pj.worker_id;
"""


# ---------------------------------------------------------------------------
# DTOs.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EnqueueRow:
    """One (audit_run_id, supplier_rut, fiscal_year) triple with optional priority."""

    audit_run_id: UUID
    supplier_rut: str
    fiscal_year: int
    priority: int = 5


@dataclass(frozen=True, slots=True)
class ProviderJob:
    """A claimed provider_jobs row.

    Intentionally distinct from `audit_agents.schemas.ProviderJob`, which
    is the *pipeline-level* descriptor (what the pipeline driver reads).
    This class mirrors the raw DB columns the queue returns. Call sites
    convert this to the schema-level ProviderJob before dispatching to
    `run_provider_pipeline`.
    """

    job_id: int
    audit_run_id: UUID
    supplier_rut: str
    fiscal_year: int
    priority: int
    status: str
    attempts: int


# ---------------------------------------------------------------------------
# enqueue — idempotent bulk insert.
# ---------------------------------------------------------------------------


_ENQUEUE_SQL = """
INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority)
VALUES ($1, $2, $3, $4)
ON CONFLICT (audit_run_id, supplier_rut, fiscal_year) DO NOTHING
RETURNING id;
"""


async def enqueue(
    pool: asyncpg.Pool,
    *,
    audit_run_id: UUID,
    rows: Sequence[EnqueueRow],
) -> int:
    """Bulk-insert queued jobs; return count of NEWLY inserted rows.

    Duplicates (same audit_run_id/rut/year) are silently skipped via the
    UNIQUE key — the replay-safe idempotency guarantee.
    Caller supplies the `audit_run_id` at the call-site for symmetry with
    `dequeue`; each row must carry the same `audit_run_id` — a mismatch
    is a programmer error, caught by the assert below.
    """
    if not rows:
        return 0
    for r in rows:
        assert r.audit_run_id == audit_run_id, (
            f"EnqueueRow.audit_run_id mismatch: {r.audit_run_id} != {audit_run_id}"
        )
    inserted = 0
    async with pool.acquire() as conn, conn.transaction():
        for r in rows:
            row = await conn.fetchrow(
                _ENQUEUE_SQL,
                r.audit_run_id,
                r.supplier_rut,
                r.fiscal_year,
                r.priority,
            )
            if row is not None:
                inserted += 1

    # Prometheus counter. Lazy import keeps the queue module pure-SQL from
    # unit-test callers' POV.
    if inserted > 0:
        try:
            from audit_agents.obs import metrics as _obs_metrics

            _obs_metrics.increment_jobs_enqueued(inserted)
        except Exception:  # pragma: no cover - defensive only
            pass
    return inserted


# ---------------------------------------------------------------------------
# dequeue.
# ---------------------------------------------------------------------------


async def dequeue(
    pool: asyncpg.Pool,
    *,
    worker_id: str,
    lease_seconds: int = 300,
) -> ProviderJob | None:
    """Claim one queued/stale-lease row; return None if no row is eligible.

    The per-supplier advisory lock is applied inside the outer UPDATE
    predicate so concurrent workers contending for the same supplier are
    filtered out — only the first gets the row; the losers return None (or
    pick up a different eligible row on retry).

    Transaction scope: the advisory lock is `xact`-scoped; we open a
    single transaction around the UPDATE so commit naturally releases
    the lock. For a claimed row, the supplier remains locked only for
    the duration of this function's transaction — long enough to UPDATE
    and RETURN but not across the pipeline. The *running* status +
    `lease_expires_at` carry the real serialization guarantee across the
    rest of the job lifetime.
    """
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(DEQUEUE_SQL, worker_id, lease_seconds)
    if row is None:
        return None
    return ProviderJob(
        job_id=int(row["id"]),
        audit_run_id=row["audit_run_id"],
        supplier_rut=row["supplier_rut"],
        fiscal_year=int(row["fiscal_year"]),
        priority=int(row["priority"]),
        status=row["status"],
        attempts=int(row["attempts"]),
    )


# ---------------------------------------------------------------------------
# mark_done / mark_failed_or_retry.
# ---------------------------------------------------------------------------


_MARK_DONE_SQL = """
UPDATE provider_jobs
   SET status           = 'done',
       completed_at     = now(),
       lease_expires_at = NULL,
       worker_id        = NULL
 WHERE id = $1;
"""


async def mark_done(pool: asyncpg.Pool, job_id: int) -> None:
    """Transition a running job to done; clear lease + worker."""
    async with pool.acquire() as conn:
        await conn.execute(_MARK_DONE_SQL, job_id)


_COUNT_ATTEMPTS_SQL = "SELECT attempts FROM provider_jobs WHERE id = $1;"

_MARK_RETRY_SQL = """
UPDATE provider_jobs
   SET status           = 'queued',
       lease_expires_at = NULL,
       worker_id        = NULL,
       error_note       = $2
 WHERE id = $1;
"""

_MARK_FAILED_SQL = """
UPDATE provider_jobs
   SET status           = 'failed',
       completed_at     = now(),
       lease_expires_at = NULL,
       worker_id        = NULL,
       error_note       = $2
 WHERE id = $1;
"""


async def mark_failed_or_retry(
    pool: asyncpg.Pool,
    job_id: int,
    *,
    error_note: str,
    max_attempts: int = 3,
) -> str:
    """Bounce the row back to `queued` (retry) or terminal `failed`.

    Returns `"retry"` or `"failed"` so the caller can log the transition. The
    attempts counter has already been incremented by `dequeue`; we compare it
    to `max_attempts`.
    """
    async with pool.acquire() as conn:
        attempts = await conn.fetchval(_COUNT_ATTEMPTS_SQL, job_id)
        if attempts is None:
            # Row vanished (caller bug, or DELETE from another path);
            # return "failed" so the caller stops retrying.
            return "failed"
        if int(attempts) < max_attempts:
            await conn.execute(_MARK_RETRY_SQL, job_id, error_note)
            return "retry"
        await conn.execute(_MARK_FAILED_SQL, job_id, error_note)
        return "failed"


# ---------------------------------------------------------------------------
# heartbeat_lease.
# ---------------------------------------------------------------------------


_HEARTBEAT_SQL = """
UPDATE provider_jobs
   SET lease_expires_at = now() + ($2::int * interval '1 second')
 WHERE id = $1
   AND status = 'running';
"""


async def heartbeat_lease(
    pool: asyncpg.Pool,
    job_id: int,
    *,
    lease_seconds: int = 300,
) -> None:
    """Extend `lease_expires_at` on a running row; no-op otherwise.

    The `status = 'running'` predicate is load-bearing — a heartbeat
    must NEVER revive a `done`/`failed`/`cost_exceeded` row. The
    pipeline's background heartbeat task therefore swallows all
    exceptions AND tolerates the row having moved out of running under
    it (race with a concurrent cancel path).
    """
    async with pool.acquire() as conn:
        await conn.execute(_HEARTBEAT_SQL, job_id, lease_seconds)


def _touch_unused(*_: Any) -> None:  # pragma: no cover
    """Silence `unused-import` noise in some toolchains."""


__all__ = [
    "DEQUEUE_SQL",
    "EnqueueRow",
    "ProviderJob",
    "dequeue",
    "enqueue",
    "heartbeat_lease",
    "mark_done",
    "mark_failed_or_retry",
]
