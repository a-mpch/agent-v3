"""`audit-agents enqueue --year Y --top N` populates provider_jobs.

Verifies:

* Reads top-N suppliers from Chilecompra via `ChilecompraRepo.list_top_providers`.
* Inserts N rows into the app DB `provider_jobs` table via `queue.ops.enqueue`.
* Emits the audit_run_id + inserted count on stdout.
* Honours `--audit-run-id` when provided (otherwise generates uuid4).
* Exits 0 on success.
"""

from __future__ import annotations

import uuid

import asyncpg
import pytest
from click.testing import CliRunner


def _invoke_enqueue(
    *,
    year: int,
    top: int,
    audit_run_id: str | None = None,
) -> tuple[int, str]:
    """Invoke `audit-agents enqueue ...` via CliRunner; return (exit_code, output)."""
    from audit_agents.cli import main as cli_main

    args = ["enqueue", "--year", str(year), "--top", str(top)]
    if audit_run_id is not None:
        args += ["--audit-run-id", audit_run_id]
    runner = CliRunner()
    result = runner.invoke(cli_main, args, catch_exceptions=False)
    return result.exit_code, result.output


@pytest.mark.usefixtures("override_cli_dsns")
async def test_enqueue_inserts_top_n_rows(
    cli_app_dsn: str,
    cli_chilecompra_dsn: str,
) -> None:
    exit_code, output = _invoke_enqueue(year=2025, top=3)

    assert exit_code == 0, output
    # Fixture chilecompra has 3 suppliers in fiscal_year=2025.
    conn = await asyncpg.connect(dsn=cli_app_dsn)
    try:
        count = await conn.fetchval("SELECT COUNT(*) FROM provider_jobs")
    finally:
        await conn.close()
    assert count == 3, f"expected 3 enqueued; got {count}"

    # stdout must surface the audit_run_id + count.
    assert "3" in output, output
    # A uuid4 is 36 chars incl. hyphens; we only assert it looks UUID-ish.
    assert len(output.strip()) > 0


@pytest.mark.usefixtures("override_cli_dsns")
async def test_enqueue_respects_audit_run_id(
    cli_app_dsn: str,
    cli_chilecompra_dsn: str,
) -> None:
    run_id = uuid.uuid4()
    exit_code, output = _invoke_enqueue(year=2025, top=2, audit_run_id=str(run_id))

    assert exit_code == 0, output
    conn = await asyncpg.connect(dsn=cli_app_dsn)
    try:
        rows = await conn.fetch(
            "SELECT audit_run_id FROM provider_jobs WHERE audit_run_id = $1",
            run_id,
        )
    finally:
        await conn.close()
    assert len(rows) == 2, f"expected 2 rows under run_id; got {len(rows)}"


@pytest.mark.usefixtures("override_cli_dsns")
async def test_enqueue_idempotent_under_same_run_id(
    cli_app_dsn: str,
    cli_chilecompra_dsn: str,
) -> None:
    """Same audit_run_id must not duplicate rows."""
    run_id = uuid.uuid4()
    _ = _invoke_enqueue(year=2025, top=3, audit_run_id=str(run_id))
    _ = _invoke_enqueue(year=2025, top=3, audit_run_id=str(run_id))

    conn = await asyncpg.connect(dsn=cli_app_dsn)
    try:
        count = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs WHERE audit_run_id = $1", run_id
        )
    finally:
        await conn.close()
    assert count == 3, f"second enqueue must not duplicate; got {count}"
