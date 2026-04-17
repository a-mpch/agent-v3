"""`audit-agents start --workers N` drains fixture jobs.

The CLI wires a worker pool via `pipeline.pool.run_pool` + a deterministic
mock runner injected through the pipeline DI seam. The test exercises
the dispatch path by monkeypatching the CLI-level `_build_run_agent`
hook to return the pool test's canned-output runner.

Expected behavior:

* `audit-agents start --workers 2` spawns 2 workers against the queue.
* The CLI installs a stop condition (for tests: polls until drained).
* Exit code 0 on graceful shutdown.
* Jobs reach `status='done'` without stranding rows in queued/running.
"""

from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest
from click.testing import CliRunner


async def _enqueue_seed(pool: asyncpg.Pool, ruts: list[str]) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with pool.acquire() as conn:
        for rut in ruts:
            await conn.execute(
                "INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority) "
                "VALUES ($1, $2, $3, $4)",
                run_id,
                rut,
                2025,
                5,
            )
    return run_id


@pytest.mark.usefixtures("override_cli_dsns", "stub_toolbox_build")
async def test_start_drains_mocked_fixture_jobs(
    app_pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from audit_agents import cli as cli_mod

    ruts = ["11111111-1", "22222222-2", "33333333-3"]
    run_id = await _enqueue_seed(app_pool, ruts)

    # Plug in the canned mock runner for stage outputs.
    from tests.pool.conftest import canned_outputs, make_mock_runner

    rut_outputs = {r: canned_outputs(r) for r in ruts}
    mock_run_agent = make_mock_runner(rut_outputs=rut_outputs)

    monkeypatch.setattr(cli_mod, "_build_run_agent", lambda: mock_run_agent)

    # Drive stop-on-drain via a monkey-patched helper so the CLI exits
    # once the queue is empty rather than blocking on SIGTERM.
    async def _stop_when_empty(pool: asyncpg.Pool, stop_event: asyncio.Event) -> None:
        while True:
            async with pool.acquire() as conn:
                remaining = await conn.fetchval(
                    "SELECT COUNT(*) FROM provider_jobs WHERE status IN ('queued','running')"
                )
            if int(remaining or 0) == 0:
                stop_event.set()
                return
            await asyncio.sleep(0.1)

    monkeypatch.setattr(cli_mod, "_stop_when_drained", _stop_when_empty)
    monkeypatch.setattr(cli_mod, "_install_signal_handlers_in_pool", lambda: False)

    runner = CliRunner()
    result = runner.invoke(cli_mod.main, ["start", "--workers", "2"], catch_exceptions=False)

    assert result.exit_code == 0, result.output

    async with app_pool.acquire() as conn:
        done = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs WHERE status = 'done' AND audit_run_id = $1",
            run_id,
        )
        stuck = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs "
            "WHERE status IN ('queued','running') AND audit_run_id = $1",
            run_id,
        )
    assert done == 3, f"expected 3 done; got {done}; output={result.output}"
    assert stuck == 0, f"no job should be stranded; got {stuck}"


@pytest.mark.usefixtures("override_cli_dsns", "stub_toolbox_build")
async def test_start_accepts_audit_run_id(
    app_pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--audit-run-id UUID` must accept a valid uuid without crashing.

    We don't need jobs in the queue for this one — the CLI validates the
    arg before any pool setup and exits with 0 once the stop-when-drained
    hook trips on the empty queue.
    """
    from audit_agents import cli as cli_mod

    # No seed — queue is empty, stopper trips immediately.
    async def _stop_immediately(pool: asyncpg.Pool, stop_event: asyncio.Event) -> None:
        del pool
        stop_event.set()

    monkeypatch.setattr(cli_mod, "_stop_when_drained", _stop_immediately)
    monkeypatch.setattr(cli_mod, "_build_run_agent", lambda: None)
    monkeypatch.setattr(cli_mod, "_install_signal_handlers_in_pool", lambda: False)

    run_id = str(uuid.uuid4())
    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["start", "--workers", "1", "--audit-run-id", run_id],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output


def test_start_help_renders() -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(cli_main, ["start", "--help"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "--workers" in result.output
    assert "--audit-run-id" in result.output
