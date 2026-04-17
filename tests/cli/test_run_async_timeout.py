"""`_run_async`'s thread-shim `join` honours a timeout.

Pre-fix: the shim called `t.join()` with no timeout. A background
coroutine that never completed (stuck pool acquire, deadlocked
pipeline, etc.) stranded the entire CLI invocation forever — the
operator had to SIGKILL the process to recover.

Post-fix: the shim reads `Settings().cli_async_timeout_seconds`
(default 3600, overridable via `AUDIT_AGENTS_CLI_ASYNC_TIMEOUT_SECONDS`)
and raises `click.ClickException` if the join exceeds it.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator

import click
import pytest


@pytest.fixture(autouse=True)
def _baseline_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Settings() needs minimal env to validate."""
    monkeypatch.setenv("XAI_API_KEY", "k")
    monkeypatch.setenv("DEQUIENES_API_KEY", "k")
    monkeypatch.setenv("CHILECOMPRA_DSN", "postgresql://x:x@h/c")
    monkeypatch.setenv("MINISTRIES_DSN", "postgresql://x:x@h/m")
    monkeypatch.setenv("DIPRES_DSN", "postgresql://x:x@h/d")
    yield


async def test_run_async_raises_click_exception_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A coroutine that runs past the ceiling must abort with ClickException.

    We call `_run_async` from WITHIN an async test — that's the
    nested-loop path, where the shim spins up a background thread.
    We give the coroutine more work than the 1-second ceiling allows
    and assert the shim aborts.
    """
    from audit_agents.cli import _run_async

    # 1-second ceiling via the env-var override.
    monkeypatch.setenv("AUDIT_AGENTS_CLI_ASYNC_TIMEOUT_SECONDS", "1")

    slept_event = threading.Event()

    async def _hung_coroutine() -> None:
        # Sleep well past the 1s ceiling. The shim should abort long
        # before this returns.
        await asyncio.sleep(30.0)
        slept_event.set()  # must never fire — the shim killed us first

    with pytest.raises(click.ClickException) as exc_info:
        _run_async(_hung_coroutine())

    assert "cli_async_timeout_seconds" in str(exc_info.value.message), (
        f"timeout ClickException must mention the setting it exceeded; "
        f"got {exc_info.value.message!r}"
    )
    # The hung coroutine never completed.
    assert not slept_event.is_set(), "coroutine should have been abandoned, not completed"


def test_run_async_happy_path_still_returns_value() -> None:
    """A fast coroutine must still return its value (no regression)."""
    from audit_agents.cli import _run_async

    async def _fast() -> int:
        return 42

    # No running loop — happy path; goes through `asyncio.run` (not the
    # thread shim). The bug is in the thread-shim path only, but we
    # probe both for completeness.
    assert _run_async(_fast()) == 42


async def test_run_async_thread_shim_happy_path_returns_value() -> None:
    """Fast coroutine through the thread-shim path (async-test caller)."""
    from audit_agents.cli import _run_async

    async def _fast() -> str:
        await asyncio.sleep(0.01)
        return "ok"

    assert _run_async(_fast()) == "ok"


def test_cli_async_timeout_setting_default() -> None:
    """`Settings().cli_async_timeout_seconds` defaults to 3600."""
    from audit_agents.config import Settings

    settings = Settings()  # type: ignore[call-arg]
    assert settings.cli_async_timeout_seconds == 3600
