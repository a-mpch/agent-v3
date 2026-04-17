"""Regression coverage for `audit-agents results` reader DSN usage.

The auditor read CLI MUST run under the SELECT-only
`audit_reader` Postgres role. Pre-fix, `results_cmd` opened its pool
via `_app_dsn()` — the writable DSN — so a bug in the query builder
that tried to INSERT into `audit_results` would succeed silently.

Post-fix: `results_cmd` resolves via `_reader_dsn()`, which reads
`AUDIT_AGENTS_READER_DSN` first and only falls back to the writable
DSN if the reader env var is not set.

We patch `asyncpg.create_pool` and inspect the DSN it receives.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner


class _FakePool:
    """Minimal stand-in for an asyncpg.Pool.

    `asyncpg.Pool.acquire()` returns an async context manager (NOT a
    coroutine); `async with pool.acquire() as conn:` is the idiom. So
    `acquire` is a plain method that returns `self` — and we also
    implement `__aenter__`/`__aexit__` so the same instance acts as
    the context manager.
    """

    def acquire(self) -> _FakePool:
        return self

    async def __aenter__(self) -> _FakePool:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None

    async def close(self) -> None:
        return None

    async def fetch(self, *_args: Any, **_kwargs: Any) -> list[Any]:
        return []


async def _fake_create_pool(*_args: Any, **kwargs: Any) -> _FakePool:
    """Capture the DSN and return a minimal fake pool."""
    _created_dsns.append(kwargs.get("dsn") or (_args[0] if _args else None))
    return _FakePool()


_created_dsns: list[str | None] = []


@pytest.fixture(autouse=True)
def _clear_captured() -> None:
    _created_dsns.clear()


def test_results_uses_reader_dsn_when_env_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With AUDIT_AGENTS_READER_DSN set, results_cmd MUST use it."""
    from audit_agents import cli as cli_mod

    reader_dsn = "postgresql://audit_reader:audit_reader@127.0.0.1:5435/sentinel_reader"
    writable_dsn = "postgresql://postgres:postgres@127.0.0.1:5435/sentinel_app"

    monkeypatch.setenv("AUDIT_AGENTS_APP_DSN", writable_dsn)
    monkeypatch.setenv("AUDIT_AGENTS_READER_DSN", reader_dsn)
    # Baseline env vars so Settings() validates if anything in the CLI
    # constructs it.
    monkeypatch.setenv("XAI_API_KEY", "k")
    monkeypatch.setenv("DEQUIENES_API_KEY", "k")
    monkeypatch.setenv("CHILECOMPRA_DSN", writable_dsn)
    monkeypatch.setenv("MINISTRIES_DSN", writable_dsn)
    monkeypatch.setenv("DIPRES_DSN", writable_dsn)

    # Patch asyncpg.create_pool so no real connection is attempted.
    import asyncpg as _asyncpg

    monkeypatch.setattr(_asyncpg, "create_pool", AsyncMock(side_effect=_fake_create_pool))

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["results", "--severity", "LOW", "--year", "2025", "--format", "json"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    assert _created_dsns, "create_pool should have been called"
    assert _created_dsns[0] == reader_dsn, (
        f"results_cmd must open pool with AUDIT_AGENTS_READER_DSN "
        f"({reader_dsn!r}), got {_created_dsns[0]!r}. Pre-fix this was the "
        f"writable app DSN {writable_dsn!r}."
    )
    # Negative check — the writable DSN must NOT have been used for this call.
    assert writable_dsn not in _created_dsns, (
        f"writable DSN must NOT be opened by results_cmd when "
        f"AUDIT_AGENTS_READER_DSN is set; captured={_created_dsns!r}"
    )


def test_results_falls_back_to_app_dsn_when_reader_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no AUDIT_AGENTS_READER_DSN, fall back to the writable DSN.

    This preserves the pre-fix dev ergonomics — a developer who hasn't
    provisioned the reader role can still run `audit-agents results`.
    """
    from audit_agents import cli as cli_mod

    writable_dsn = "postgresql://postgres:postgres@127.0.0.1:5435/sentinel_fallback"

    monkeypatch.delenv("AUDIT_AGENTS_READER_DSN", raising=False)
    monkeypatch.setenv("AUDIT_AGENTS_APP_DSN", writable_dsn)
    monkeypatch.setenv("XAI_API_KEY", "k")
    monkeypatch.setenv("DEQUIENES_API_KEY", "k")
    monkeypatch.setenv("CHILECOMPRA_DSN", writable_dsn)
    monkeypatch.setenv("MINISTRIES_DSN", writable_dsn)
    monkeypatch.setenv("DIPRES_DSN", writable_dsn)

    import asyncpg as _asyncpg

    monkeypatch.setattr(_asyncpg, "create_pool", AsyncMock(side_effect=_fake_create_pool))

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["results", "--severity", "LOW", "--year", "2025", "--format", "json"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    assert _created_dsns == [writable_dsn], (
        f"results_cmd must fall back to AUDIT_AGENTS_APP_DSN when the reader "
        f"DSN is unset; got {_created_dsns!r}"
    )


def test_reader_dsn_resolver_prefers_reader_env() -> None:
    """Unit-level probe — `_reader_dsn()` resolution precedence."""
    import os
    from unittest.mock import patch

    from audit_agents.cli import _reader_dsn

    with patch.dict(
        os.environ,
        {
            "AUDIT_AGENTS_READER_DSN": "postgresql://r:r@h/reader_db",
            "AUDIT_AGENTS_APP_DSN": "postgresql://a:a@h/app_db",
            "CHILECOMPRA_DSN": "postgresql://c:c@h/chilecompra",
        },
        clear=True,
    ):
        assert _reader_dsn() == "postgresql://r:r@h/reader_db"

    with patch.dict(
        os.environ,
        {
            "AUDIT_AGENTS_APP_DSN": "postgresql://a:a@h/app_db",
            "CHILECOMPRA_DSN": "postgresql://c:c@h/chilecompra",
        },
        clear=True,
    ):
        # No reader DSN -> fall back to app DSN.
        assert _reader_dsn() == "postgresql://a:a@h/app_db"
