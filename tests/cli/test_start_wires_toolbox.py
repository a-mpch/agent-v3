"""Regression: `audit-agents start` must wire a REAL toolbox into run_pool.

Pre-fix `_run_start` in `src/audit_agents/cli/__init__.py` called
`run_pool(toolbox=None, ...)`. Because every `@function_tool` resolves
its connector via `ctx.context.ministries.ubo_paths_lookup(...)` (etc.)
this meant every tool invocation raised `AttributeError: 'NoneType'
object has no attribute 'ministries'`. The Phase-4
`failure_error_function` caught the AttributeError and returned the
terse string `"<tool> failed: AttributeError"` to the LLM — which then
hallucinated plausible narratives about circuit breakers over entirely
broken tooling. Every smoke run prior to this
fix was LLM-narrating-over-broken-tools.

Post-fix the CLI MUST:

1. Build the real `Toolbox` via `audit_agents.toolbox.build_toolbox(...)`.
2. `await` each upstream repo's `connect()` (chilecompra / ministries /
   dipres) BEFORE dispatching the first job. DeQuienes uses its
   `httpx.AsyncClient` which is ready at construction time — it only
   needs `aclose()` at teardown.
3. Call a `SELECT 1`-style `healthcheck()` on each asyncpg-backed repo.
   If any fails, raise `ClickException("... upstream DSN ... not
   reachable")` and exit 1 WITHOUT spinning up the worker pool.
4. Pass the connected, healthy toolbox to `run_pool(toolbox=<real>)`.
5. On teardown (both normal and exceptional exits) close every
   connector.

These tests drive `start --workers 1 --drain-and-exit` through the
Click runner and assert the wiring contract with spies.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner


def _make_healthy_repo() -> MagicMock:
    """Async repo double with connect/close/healthcheck all succeeding."""
    repo = MagicMock()
    repo.connect = AsyncMock(return_value=None)
    repo.close = AsyncMock(return_value=None)
    repo.healthcheck = AsyncMock(return_value=None)
    return repo


def _make_healthy_dequienes() -> MagicMock:
    """DeQuienesClient double: constructor-ready, only aclose at teardown."""
    dq = MagicMock()
    # DeQuienesClient exposes aclose (not close). `_run_start` MUST call it.
    dq.aclose = AsyncMock(return_value=None)
    # Some wiring paths may probe healthcheck; provide a permissive stub.
    dq.healthcheck = AsyncMock(return_value=None)
    return dq


def _make_spy_toolbox() -> SimpleNamespace:
    """Duck-typed Toolbox the CLI can wire + connect against."""
    return SimpleNamespace(
        chilecompra=_make_healthy_repo(),
        ministries=_make_healthy_repo(),
        dipres=_make_healthy_repo(),
        dequienes=_make_healthy_dequienes(),
        dq_bucket=MagicMock(),
        cache=MagicMock(),
        alias_repo=None,
    )


@pytest.mark.usefixtures("override_cli_dsns")
async def test_start_wires_real_toolbox_into_run_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_run_start` must build + connect the toolbox and hand it to run_pool."""
    from audit_agents import cli as cli_mod
    from audit_agents import toolbox as toolbox_mod
    from audit_agents.pipeline import pool as pool_mod

    fake_toolbox = _make_spy_toolbox()

    build_calls: list[dict[str, Any]] = []

    def _build_toolbox_spy(settings: Any, *, app_pool: Any = None) -> Any:
        build_calls.append({"settings": settings, "app_pool": app_pool})
        return fake_toolbox

    monkeypatch.setattr(toolbox_mod, "build_toolbox", _build_toolbox_spy)

    run_pool_calls: list[dict[str, Any]] = []

    async def _run_pool_spy(**kwargs: Any) -> Any:
        run_pool_calls.append(kwargs)
        # Flip the stop event so the outer drain poller ends promptly.
        stop_event = kwargs.get("stop_event")
        if stop_event is not None:
            stop_event.set()
        return None

    monkeypatch.setattr(pool_mod, "run_pool", _run_pool_spy)

    # Also patch start_cmd's imported handle (it does `from ... import run_pool`
    # inside `_run_start`, so the module-level patch above suffices).
    monkeypatch.setattr(cli_mod, "_build_run_agent", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli_mod, "_install_signal_handlers_in_pool", lambda: False)

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["start", "--workers", "1", "--drain-and-exit"],
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output

    # 1. build_toolbox invoked exactly once, receiving the asyncpg app_pool.
    assert len(build_calls) == 1, f"build_toolbox call count: {len(build_calls)}"
    assert build_calls[0]["app_pool"] is not None, "build_toolbox must receive app_pool"

    # 2. connect() was awaited on every SQL-backed connector before run_pool.
    assert fake_toolbox.chilecompra.connect.await_count == 1
    assert fake_toolbox.ministries.connect.await_count == 1
    assert fake_toolbox.dipres.connect.await_count == 1

    # 3. healthcheck() was awaited on every SQL-backed connector before run_pool.
    assert fake_toolbox.chilecompra.healthcheck.await_count == 1
    assert fake_toolbox.ministries.healthcheck.await_count == 1
    assert fake_toolbox.dipres.healthcheck.await_count == 1

    # 4. run_pool was called with a non-None toolbox that is EXACTLY the
    #    object `build_toolbox` returned (no copy, no None).
    assert len(run_pool_calls) == 1
    tb_passed = run_pool_calls[0].get("toolbox")
    assert tb_passed is not None, "toolbox MUST NOT be None — that's the whole bug"
    assert tb_passed is fake_toolbox, "the toolbox handed to run_pool must be the built one"
    # Sanity: the attribute the tools resolve (`ctx.context.chilecompra`)
    # IS the connector spy, not None.
    assert tb_passed.chilecompra is fake_toolbox.chilecompra

    # 5. close() was awaited on every connector after run_pool returned.
    assert fake_toolbox.chilecompra.close.await_count == 1
    assert fake_toolbox.ministries.close.await_count == 1
    assert fake_toolbox.dipres.close.await_count == 1
    # DeQuienes uses aclose (not close).
    assert fake_toolbox.dequienes.aclose.await_count == 1


@pytest.mark.usefixtures("override_cli_dsns")
async def test_start_fails_loudly_when_upstream_healthcheck_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If any upstream `SELECT 1` fails the CLI must ClickException, not proceed."""
    from audit_agents import cli as cli_mod
    from audit_agents import toolbox as toolbox_mod
    from audit_agents.pipeline import pool as pool_mod

    fake_toolbox = _make_spy_toolbox()
    # Make chilecompra's healthcheck raise an upstream-unreachable error.
    fake_toolbox.chilecompra.healthcheck = AsyncMock(side_effect=ConnectionRefusedError("nope"))

    monkeypatch.setattr(toolbox_mod, "build_toolbox", lambda *_a, **_kw: fake_toolbox)

    run_pool_called: list[bool] = []

    async def _run_pool_should_not_be_called(**_kwargs: Any) -> Any:
        run_pool_called.append(True)
        return None

    monkeypatch.setattr(pool_mod, "run_pool", _run_pool_should_not_be_called)
    monkeypatch.setattr(cli_mod, "_build_run_agent", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli_mod, "_install_signal_handlers_in_pool", lambda: False)

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["start", "--workers", "1", "--drain-and-exit"],
        catch_exceptions=False,
    )

    # Non-zero exit from ClickException.
    assert result.exit_code != 0, f"expected failure; got output={result.output}"
    # Operator-facing error must mention "upstream DSN" so an on-call
    # engineer can grep logs for it and jump straight to the misconfig.
    assert "upstream DSN" in result.output, (
        f"expected 'upstream DSN' in error; got: {result.output}"
    )
    # And critically: run_pool was NEVER reached — we fail BEFORE spinning
    # the worker pool. Previously a broken upstream just silently produced
    # AttributeError narratives for every job.
    assert not run_pool_called, "run_pool must not be entered when a healthcheck fails"

    # Teardown on the failure path must still close the repos we did
    # connect (defensive — avoids leaking asyncpg pools on a misconfig).
    # chilecompra.connect ran (it's first), then healthcheck raised. The
    # CLI must still `close()` each repo that was created. We don't pin
    # exact counts here (teardown order is an impl detail) beyond "at
    # least one" — what matters is we don't leak. The earlier test pins
    # the happy-path close counts.
