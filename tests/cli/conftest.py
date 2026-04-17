"""CLI test fixtures.

CLI tests rely on:

1. A writable app DB (`provider_jobs`, `pipeline_state`, `audit_results`,
   `harness_meters`, `llm_cache`) — mirrors the Phase-7/8 seeded pool DB.
2. The chilecompra DB seeded with synthetic top-suppliers so
   `audit-agents enqueue --year Y --top N` has something to pull from.
3. `_seed_settings_env` so `Settings()` validates when the CLI loads
   configuration; DSNs point at the Janitor-managed per-test databases.
4. `click.testing.CliRunner` — invoked directly by each test; the
   fixture layer only provides the env + DB state.

We re-use the `audit_agents_app_phase10_test` database on the
chilecompra container as the app DB (matches the Phase-8 pattern). The
chilecompra fixture DB from `tests/conftest.py` is re-applied here via
the shared schema fixture so both upstream + app live on the same
container (simplifies the one-time provisioning story).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import pytest_asyncio
from pytest_postgresql import factories

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "schema"


cli_app_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_app_phase10_test",
)
cli_app_db = factories.postgresql("cli_app_proc")


cli_chilecompra_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="chilecompra_phase10_test",
)
cli_chilecompra_db = factories.postgresql("cli_chilecompra_proc")


def _read_up(path: Path) -> str:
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


_APP_MIGRATIONS = (
    "005_provider_jobs.sql",
    "003_pipeline_state.sql",
    "004_audit_results.sql",
    "006_harness_meters.sql",
    "007_llm_cache.sql",
    "008_pipeline_state_extend.sql",
)


@pytest.fixture
def seeded_cli_app_db(cli_app_db: object) -> object:
    """Apply the Phase-7/8 app migrations to a fresh CLI app DB."""
    with cli_app_db.cursor() as cur:  # type: ignore[attr-defined]
        for name in _APP_MIGRATIONS:
            path = MIGRATIONS_DIR / name
            assert path.exists(), f"missing migration: {path}"
            cur.execute(_read_up(path))
    cli_app_db.commit()  # type: ignore[attr-defined]
    return cli_app_db


@pytest.fixture
def cli_app_dsn(seeded_cli_app_db: object) -> str:
    info = seeded_cli_app_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture
def seeded_cli_chilecompra_db(cli_chilecompra_db: object) -> object:
    sql_path = FIXTURES_DIR / "chilecompra.sql"
    assert sql_path.exists(), f"missing fixture: {sql_path}"
    with cli_chilecompra_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(sql_path.read_text(encoding="utf-8"))
    cli_chilecompra_db.commit()  # type: ignore[attr-defined]
    return cli_chilecompra_db


@pytest.fixture
def cli_chilecompra_dsn(seeded_cli_chilecompra_db: object) -> str:
    info = seeded_cli_chilecompra_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture(autouse=True)
def _seed_cli_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Populate the env vars Settings() reads before any CLI loads config."""
    monkeypatch.setenv("XAI_API_KEY", "test-xai-key")
    monkeypatch.setenv("DEQUIENES_API_KEY", "test-dq-key")
    # DSNs are overridden per-test via the `cli_chilecompra_dsn` fixture
    # once we know the Janitor-allocated port; the default placeholders
    # exist so `Settings()` validates even in tests that don't touch DBs.
    monkeypatch.setenv(
        "CHILECOMPRA_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra_test",
    )
    monkeypatch.setenv(
        "MINISTRIES_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5439/ministries_test",
    )
    monkeypatch.setenv(
        "DIPRES_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5440/dipres_test",
    )
    try:
        from audit_agents.agents import _load_settings

        _load_settings.cache_clear()
    except ImportError:
        pass
    yield
    try:
        from audit_agents.agents import _load_settings

        _load_settings.cache_clear()
    except ImportError:
        pass


@pytest_asyncio.fixture
async def app_pool(cli_app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    """Open a write-capable app pool against the Janitor DB."""
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(cli_app_dsn)
    try:
        yield p
    finally:
        await p.close()


@pytest.fixture
def override_cli_dsns(
    monkeypatch: pytest.MonkeyPatch,
    cli_app_dsn: str,
    cli_chilecompra_dsn: str,
) -> None:
    """Point the CLI's DSN resolution at the Janitor-managed DBs.

    The CLI reads env var `AUDIT_AGENTS_APP_DSN` as the connection string
    for the app pool, falling back to `CHILECOMPRA_DSN` (upstream +
    app-table writes share the chilecompra container in MVP). Tests
    explicitly set the env so there is no confusion at runtime.
    """
    monkeypatch.setenv("AUDIT_AGENTS_APP_DSN", cli_app_dsn)
    monkeypatch.setenv("CHILECOMPRA_DSN", cli_chilecompra_dsn)


@pytest.fixture
def stub_toolbox_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub `audit_agents.toolbox.build_toolbox` with a no-I/O spy.

    `_run_start` now (post-toolbox-fix) constructs and connects the
    real Toolbox against CHILECOMPRA_DSN / MINISTRIES_DSN / DIPRES_DSN.
    The pre-existing CLI start tests only spin up a chilecompra fixture
    DB — they don't provision ministries/dipres — so a real `connect()`
    would fail with `InvalidCatalogNameError`. These tests exercise the
    worker-dispatch wiring through a canned mock runner; the toolbox
    content is irrelevant, so we short-circuit it. Tests that DO assert
    on toolbox wiring (`test_start_wires_toolbox.py`) wire their own
    spy and skip this fixture.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    def _repo() -> MagicMock:
        r = MagicMock()
        r.connect = AsyncMock(return_value=None)
        r.close = AsyncMock(return_value=None)
        r.healthcheck = AsyncMock(return_value=None)
        return r

    def _dq() -> MagicMock:
        d = MagicMock()
        d.aclose = AsyncMock(return_value=None)
        return d

    stub = SimpleNamespace(
        chilecompra=_repo(),
        ministries=_repo(),
        dipres=_repo(),
        dequienes=_dq(),
        dq_bucket=MagicMock(),
        cache=MagicMock(),
        alias_repo=None,
    )

    from audit_agents import toolbox as toolbox_mod

    monkeypatch.setattr(toolbox_mod, "build_toolbox", lambda *_a, **_kw: stub)


__all__: list[str] = [
    "app_pool",
    "cli_app_dsn",
    "cli_chilecompra_dsn",
    "override_cli_dsns",
    "stub_toolbox_build",
]


# Silence noisy unused import warnings in strict lint configurations.
_ = os  # pragma: no cover
_ = Any  # pragma: no cover
