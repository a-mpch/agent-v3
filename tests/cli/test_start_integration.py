"""`audit-agents start` actually wires a functional runner.

Pre-fix: `_build_run_agent()` returned `None`. `run_pool` → every
worker → `run_provider_pipeline` → `await run_agent(...)` →
`TypeError: object NoneType can't be used in 'await' expression`. The
MVP start command crashed on first job dispatch.

Post-fix: `_build_run_agent(app_pool)` returns a `wrap_runner(...)`
around an `agents.Runner.run` delegate. Patching `agents.Runner.run`
with a deterministic mock exercises the wiring end-to-end: jobs reach
`status='done'` through the production CLI path (no
`monkeypatch.setattr(cli_mod, "_build_run_agent", ...)` shortcut).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock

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
async def test_start_uses_real_build_run_agent_with_mocked_runner(
    app_pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production `_build_run_agent` path + mocked `agents.Runner.run`.

    We DO NOT monkeypatch `cli_mod._build_run_agent` this time; instead
    we patch `agents.Runner.run` so the wrapped runner delegates to our
    fake. That proves the wrapper (cache + LiteLLM routing) is actually
    in the code path, not just the mock hook.
    """
    from audit_agents import cli as cli_mod
    from tests.pool.conftest import canned_outputs

    # Single RUT — this test is about the wiring, not multi-job dispatch.
    # (Multiple RUTs can trigger the pre-existing llm_cache dict/Pydantic
    # quirk on summarizer prompts that collapse to the same canonical
    # input — which is out-of-scope here. `test_start.py` already
    # covers the multi-RUT path with the explicit `_build_run_agent`
    # monkeypatch.)
    ruts = ["51111111-1"]
    run_id = await _enqueue_seed(app_pool, ruts)

    outputs = canned_outputs(ruts[0])

    class _FakeRunResult:
        """Minimal stand-in for `agents.Runner.run`'s return value."""

        def __init__(self, out: Any) -> None:
            self.final_output = out

            class _Usage:
                total_cost = 0.01

            self.usage = _Usage()

    async def _fake_runner_run(agent: Any, *, input: str, **_kwargs: Any) -> Any:
        return _FakeRunResult(outputs[agent.name])

    # Patch the SDK entry point that `_build_run_agent`'s `_raw_runner`
    # delegates to. This is the canonical surface.
    import agents as agents_sdk

    monkeypatch.setattr(agents_sdk.Runner, "run", AsyncMock(side_effect=_fake_runner_run))

    # Drive stop-on-drain so the CLI exits once the queue is empty.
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
    result = runner.invoke(cli_mod.main, ["start", "--workers", "1"], catch_exceptions=False)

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
    assert done == 1, (
        f"start wiring regression: jobs must reach 'done' via the real wiring; "
        f"got done={done}, stuck={stuck}, output={result.output}"
    )
    assert stuck == 0


async def test_build_run_agent_returns_callable_not_none(
    app_pool: asyncpg.Pool,
) -> None:
    """`_build_run_agent(app_pool)` MUST return an awaitable callable, never None.

    Pre-fix `_build_run_agent()` returned `None`; `await run_agent(...)`
    then crashed with TypeError. This test is the one-line canary.
    """
    from audit_agents.cli import _build_run_agent

    built = await _build_run_agent(app_pool)
    assert built is not None, "_build_run_agent must return a callable"
    assert callable(built), f"expected callable, got {type(built).__name__}"
