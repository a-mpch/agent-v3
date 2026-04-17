"""`audit-agents start --drain-and-exit` smoke-test shortcut.

The smoke workflow in `just smoke` needs a finite-lifetime start
invocation — production `start` runs until SIGTERM, but a CI-style
drain needs the command to exit cleanly once `provider_jobs` has no
queued/running rows.

With `--drain-and-exit`:
* The default `_stop_when_drained` coroutine becomes an active polling
  loop that flips the stop_event once the queue is empty.
* Exit is 0 on graceful drain.
"""

from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest
from click.testing import CliRunner


async def _enqueue(pool: asyncpg.Pool, ruts: list[str]) -> uuid.UUID:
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
async def test_start_drain_and_exit_exits_when_queue_empties(
    app_pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from audit_agents import cli as cli_mod

    ruts = ["11111111-1", "22222222-2"]
    await _enqueue(app_pool, ruts)

    from tests.pool.conftest import canned_outputs, make_mock_runner

    mock_run_agent = make_mock_runner(rut_outputs={r: canned_outputs(r) for r in ruts})
    monkeypatch.setattr(cli_mod, "_build_run_agent", lambda: mock_run_agent)
    monkeypatch.setattr(cli_mod, "_install_signal_handlers_in_pool", lambda: False)

    # Do NOT monkeypatch _stop_when_drained — with --drain-and-exit the
    # CLI must install a drain-polling stopper itself.

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["start", "--workers", "2", "--drain-and-exit"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    async with app_pool.acquire() as conn:
        stuck = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs WHERE status IN ('queued','running')"
        )
    assert int(stuck or 0) == 0, f"drain-and-exit must leave 0 unfinished; got {stuck}"


@pytest.mark.usefixtures("override_cli_dsns", "stub_toolbox_build")
async def test_start_drain_and_exit_exits_on_empty_queue(
    app_pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty queue — the stopper must trip immediately and exit 0."""
    from audit_agents import cli as cli_mod

    monkeypatch.setattr(cli_mod, "_build_run_agent", lambda: None)
    monkeypatch.setattr(cli_mod, "_install_signal_handlers_in_pool", lambda: False)

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["start", "--workers", "1", "--drain-and-exit"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output


def test_start_help_mentions_drain_and_exit() -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(cli_main, ["start", "--help"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "--drain-and-exit" in result.output

    # Ensure `asyncio` import is marked used (keeps strict lint happy).
    _ = asyncio.Event
