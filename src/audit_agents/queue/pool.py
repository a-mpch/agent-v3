"""asyncpg pool for app-owned Postgres tables.

Separate from the three upstream connector pools (chilecompra /
ministries / dipres) — those are read-only. This pool
has write access to the app-owned tables:

    provider_jobs, pipeline_state, audit_results, llm_cache,
    harness_meters, dipres_supplier_aliases, supplier_rut_resolution_cache

Runtime deploys use separated database roles (`audit_migrator`,
`audit_app`, `audit_reader`). Tests may use the local superuser on the
Postgres instance hosting `audit_agents_app`.

The pool size (5-10) is bounded because the queue does not scale with
connection count — `FOR UPDATE SKIP LOCKED` serialises at the row
level, so extra connections beyond `max_parallel_workers` would sit idle.
Keep the pool small so a runaway process does
not starve Postgres of connections for the read-only upstream pools.
"""

from __future__ import annotations

import asyncpg


async def open_app_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 10,
) -> asyncpg.Pool:
    """Create a write-capable asyncpg Pool against the app DB.

    Callers own `await pool.close()` at shutdown. The pool is not a
    context manager because the supervisor owns it across the whole
    process lifetime managed by `run_pool`.
    """
    pool = await asyncpg.create_pool(
        dsn=dsn,
        min_size=min_size,
        max_size=max_size,
    )
    # `asyncpg.create_pool` returns `Pool | None`; mypy sees Optional. We
    # assert because None is only returned if the DSN parsed but the
    # initial connection was deferred — we never use `setup=None` deferral.
    assert pool is not None, "asyncpg.create_pool returned None"
    return pool


__all__ = ["open_app_pool"]
