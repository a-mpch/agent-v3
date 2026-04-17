"""`audit-agents replay --job-id N --audit-run-id UUID` tests.

Replay re-enqueues a single job under a new (or supplied) `audit_run_id`
while preserving the idempotency guarantee: the original
`audit_results` row must remain untouched and a new row must be
appended when the pipeline runs under the new run id.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import asyncpg
import pytest
from click.testing import CliRunner


async def _seed_original_result(
    pool: asyncpg.Pool,
    *,
    supplier_rut: str,
    fiscal_year: int,
    original_run_id: uuid.UUID,
) -> int:
    """Create provider_jobs + audit_results rows that `replay` will target."""
    async with pool.acquire() as conn:
        job_id = await conn.fetchval(
            "INSERT INTO provider_jobs "
            "(audit_run_id, supplier_rut, fiscal_year, priority, status) "
            "VALUES ($1, $2, $3, $4, 'done') RETURNING id",
            original_run_id,
            supplier_rut,
            fiscal_year,
            5,
        )
        await conn.execute(
            "INSERT INTO audit_results "
            "(audit_run_id, supplier_rut, fiscal_year, aggregate_severity, total_dollars) "
            "VALUES ($1, $2, $3, 'LOW', $4)",
            original_run_id,
            supplier_rut,
            fiscal_year,
            Decimal("0.05"),
        )
    return int(job_id)


@pytest.mark.usefixtures("override_cli_dsns")
async def test_replay_appends_new_row_under_new_run_id(
    app_pool: asyncpg.Pool,
) -> None:
    from audit_agents.cli import main as cli_main

    original_run = uuid.uuid4()
    job_id = await _seed_original_result(
        app_pool,
        supplier_rut="11111111-1",
        fiscal_year=2025,
        original_run_id=original_run,
    )

    new_run = uuid.uuid4()
    runner = CliRunner()
    result = runner.invoke(
        cli_main,
        [
            "replay",
            "--job-id",
            str(job_id),
            "--audit-run-id",
            str(new_run),
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    async with app_pool.acquire() as conn:
        new_jobs = await conn.fetch(
            "SELECT * FROM provider_jobs WHERE audit_run_id = $1",
            new_run,
        )
        # Original result still there.
        original = await conn.fetch(
            "SELECT * FROM audit_results WHERE audit_run_id = $1",
            original_run,
        )
    assert len(new_jobs) == 1, f"replay must enqueue under the new run_id; got {len(new_jobs)}"
    assert new_jobs[0]["supplier_rut"] == "11111111-1"
    assert new_jobs[0]["fiscal_year"] == 2025
    assert new_jobs[0]["status"] == "queued"
    # Original audit_results row is untouched.
    assert len(original) == 1
    assert original[0]["aggregate_severity"] == "LOW"


@pytest.mark.usefixtures("override_cli_dsns")
async def test_replay_generates_fresh_run_id_when_omitted(
    app_pool: asyncpg.Pool,
) -> None:
    from audit_agents.cli import main as cli_main

    original_run = uuid.uuid4()
    job_id = await _seed_original_result(
        app_pool,
        supplier_rut="22222222-2",
        fiscal_year=2025,
        original_run_id=original_run,
    )

    runner = CliRunner()
    result = runner.invoke(
        cli_main,
        ["replay", "--job-id", str(job_id)],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    async with app_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT audit_run_id, status, supplier_rut FROM provider_jobs WHERE supplier_rut = $1",
            "22222222-2",
        )
    # Exactly one original + one replay — two distinct run_ids.
    run_ids = {r["audit_run_id"] for r in rows}
    assert len(run_ids) == 2, f"replay should create a new audit_run_id; saw {len(run_ids)}"
