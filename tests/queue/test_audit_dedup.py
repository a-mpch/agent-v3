"""Tests for ``audit_agents.queue.audit_dedup``.

The helper identifies supplier_ruts already present in ``audit_results``
for a given fiscal year. Output is a set of canonical-dashed RUTs so
membership tests via ``normalize_rut`` are trivially correct regardless
of how upstream callers format their input (dotted, dashed, dash-free).

The helper is intentionally small because enqueue filtering depends on it
remaining easy to audit.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

# ---------------------------------------------------------------------------
# Schema fixture — the top-level ``app_dsn`` applies Phase-7 migrations only
# (005/006/007). ``audit_dedup`` needs the ``audit_results`` table from
# migration 004, so we re-apply that migration in addition.
# ---------------------------------------------------------------------------


_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def _read_up_sql(name: str) -> str:
    path = _MIGRATIONS_DIR / name
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    up_idx = next(
        (i for i, line in enumerate(lines) if line.strip().lower().startswith("-- up:")),
        None,
    )
    down_idx = next(
        (i for i, line in enumerate(lines) if line.strip().lower().startswith("-- down:")),
        None,
    )
    if up_idx is not None and down_idx is not None:
        return "\n".join(lines[up_idx + 1 : down_idx])
    if down_idx is not None:
        return "\n".join(lines[:down_idx])
    return text


@pytest.fixture
def dedup_app_db(app_db: object) -> object:
    """Apply migrations 004/005/006/007 to a fresh Janitor DB.

    ``audit_dedup`` queries ``audit_results`` (migration 004) but the
    top-level ``seeded_app_db`` fixture only applies 005/006/007. We
    re-apply the superset here without disturbing other tests.
    """
    names = (
        "005_provider_jobs.sql",
        "006_harness_meters.sql",
        "007_llm_cache.sql",
        "004_audit_results.sql",
    )
    with app_db.cursor() as cur:  # type: ignore[attr-defined]
        for name in names:
            cur.execute(_read_up_sql(name))
    app_db.commit()  # type: ignore[attr-defined]
    return app_db


@pytest.fixture
def dedup_dsn(dedup_app_db: object) -> str:
    info = dedup_app_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest_asyncio.fixture
async def dedup_pool(dedup_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(dedup_dsn)
    try:
        yield p
    finally:
        await p.close()


async def _seed_audit_result(
    pool: asyncpg.Pool,
    *,
    supplier_rut: str,
    fiscal_year: int,
    aggregate_severity: str = "LOW",
    audit_run_id: uuid.UUID | None = None,
) -> None:
    """Insert one minimal audit_results row for dedup tests."""
    run_id = audit_run_id or uuid.uuid4()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO audit_results (
                audit_run_id, supplier_rut, fiscal_year, aggregate_severity
            )
            VALUES ($1, $2, $3, $4)
            """,
            run_id,
            supplier_rut,
            fiscal_year,
            aggregate_severity,
        )


# ---------------------------------------------------------------------------
# 1. Normalisation — mixed-format RUTs come out as canonical dashed form.
# ---------------------------------------------------------------------------


async def test_audited_ruts_returns_normalized_set(dedup_pool: asyncpg.Pool) -> None:
    """Seed 3 rows with one dashed, one dash-free, one dotted RUT; the helper
    returns a set of 3 canonical-dashed entries.

    Note the dash-free entry uses a DV that validates under modulo-11.
    We pick 79690660-K (canonical form) — stored dash-free as 79690660K.
    The dotted form is the same canonical value with thousand-sep dots.
    """
    from audit_agents.queue.audit_dedup import audited_ruts

    # One row stored with canonical dashed form.
    await _seed_audit_result(dedup_pool, supplier_rut="11111111-1", fiscal_year=2025)
    # One row stored dash-free (mirrors ministries.providers real-schema).
    await _seed_audit_result(dedup_pool, supplier_rut="79690660K", fiscal_year=2025)
    # One row stored with thousand-separator dots (presentation form).
    await _seed_audit_result(dedup_pool, supplier_rut="22.222.222-2", fiscal_year=2025)

    result = await audited_ruts(dedup_pool, fiscal_year=2025)

    assert result == {"11111111-1", "79690660-K", "22222222-2"}


# ---------------------------------------------------------------------------
# 2. Fiscal-year filter — only rows matching the requested year are returned.
# ---------------------------------------------------------------------------


async def test_audited_ruts_filters_by_fiscal_year(dedup_pool: asyncpg.Pool) -> None:
    from audit_agents.queue.audit_dedup import audited_ruts

    await _seed_audit_result(dedup_pool, supplier_rut="11111111-1", fiscal_year=2025)
    await _seed_audit_result(dedup_pool, supplier_rut="22222222-2", fiscal_year=2025)
    await _seed_audit_result(dedup_pool, supplier_rut="33333333-3", fiscal_year=2024)

    result = await audited_ruts(dedup_pool, fiscal_year=2025)

    assert result == {"11111111-1", "22222222-2"}


# ---------------------------------------------------------------------------
# 3. Empty DB — helper returns an empty set, not None / not a list.
# ---------------------------------------------------------------------------


async def test_audited_ruts_returns_empty_on_no_rows(dedup_pool: asyncpg.Pool) -> None:
    from audit_agents.queue.audit_dedup import audited_ruts

    result = await audited_ruts(dedup_pool, fiscal_year=2025)

    assert result == set()
    assert isinstance(result, set)


# ---------------------------------------------------------------------------
# 4. Duplicate-RUT dedup — same RUT in multiple audit_results rows collapses
#    to a single set entry.
# ---------------------------------------------------------------------------


async def test_audited_ruts_dedupes_duplicate_rut(dedup_pool: asyncpg.Pool) -> None:
    """Two rows with the same RUT and different audit_run_ids
    collapse into a single set entry.
    """
    from audit_agents.queue.audit_dedup import audited_ruts

    await _seed_audit_result(
        dedup_pool,
        supplier_rut="11111111-1",
        fiscal_year=2025,
        audit_run_id=uuid.uuid4(),
    )
    await _seed_audit_result(
        dedup_pool,
        supplier_rut="11111111-1",
        fiscal_year=2025,
        audit_run_id=uuid.uuid4(),
    )

    result = await audited_ruts(dedup_pool, fiscal_year=2025)

    assert result == {"11111111-1"}
