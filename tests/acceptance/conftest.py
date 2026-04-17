"""Acceptance test fixtures for the MVP criteria.

Acceptance runs against fixtures — 50 synthetic providers, mocked
DeQuienes + LLM runner. The fixture seeds a dedicated Chilecompra DB
on the chilecompra container so `ChilecompraRepo.list_top_providers`
can return 50 deterministic top suppliers.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from pytest_postgresql import factories

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


acc_app_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_acc_phase10_test",
)
acc_app_db = factories.postgresql("acc_app_proc")


acc_chilecompra_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="chilecompra_acc_phase10_test",
)
acc_chilecompra_db = factories.postgresql("acc_chilecompra_proc")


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


_CHILECOMPRA_MINIMAL_DDL = """
CREATE TABLE IF NOT EXISTS purchase_orders (
    id             TEXT        PRIMARY KEY,
    supplier_rut   TEXT        NOT NULL,
    supplier_name  TEXT        NOT NULL,
    buyer_rut      TEXT        NOT NULL,
    buyer_name     TEXT        NOT NULL,
    amount_clp     BIGINT      NOT NULL,
    fiscal_year    INT         NOT NULL,
    issued_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_po_supplier_year
    ON purchase_orders (supplier_rut, fiscal_year);
"""


@pytest.fixture
def seeded_acc_app_db(acc_app_db: object) -> object:
    with acc_app_db.cursor() as cur:  # type: ignore[attr-defined]
        for name in _APP_MIGRATIONS:
            path = MIGRATIONS_DIR / name
            assert path.exists(), f"missing migration: {path}"
            cur.execute(_read_up(path))
    acc_app_db.commit()  # type: ignore[attr-defined]
    return acc_app_db


@pytest.fixture
def acc_app_dsn(seeded_acc_app_db: object) -> str:
    info = seeded_acc_app_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


def _rut_for_index(i: int) -> str:
    """Synthetic RUT for provider index i (1..50).

    Format: 7-digit body zero-padded + 1-digit check. Real RUT checksums
    aren't enforced by our code path (connectors take raw strings per
    so we pick a stable synthetic pattern.
    """
    body = f"1{i:07d}"
    return f"{body}-{(i % 10)}"


@pytest.fixture
def seeded_acc_chilecompra_db(acc_chilecompra_db: object) -> object:
    with acc_chilecompra_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(_CHILECOMPRA_MINIMAL_DDL)
        for i in range(1, 51):
            rut = _rut_for_index(i)
            cur.execute(
                "INSERT INTO purchase_orders "
                "(id, supplier_rut, supplier_name, buyer_rut, buyer_name, "
                " amount_clp, fiscal_year) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (
                    f"OC-2025-ACC-{i:04d}",
                    rut,
                    f"Proveedor Acc {i}",
                    "60100000-0",
                    "Ministerio Acc",
                    100_000_000 - (i * 1000),
                    2025,
                ),
            )
    acc_chilecompra_db.commit()  # type: ignore[attr-defined]
    return acc_chilecompra_db


@pytest.fixture
def acc_chilecompra_dsn(seeded_acc_chilecompra_db: object) -> str:
    info = seeded_acc_chilecompra_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture(autouse=True)
def _seed_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XAI_API_KEY", "test-xai-key")
    monkeypatch.setenv("DEQUIENES_API_KEY", "test-dq-key")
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


@pytest.fixture
def override_acc_dsns(
    monkeypatch: pytest.MonkeyPatch,
    acc_app_dsn: str,
    acc_chilecompra_dsn: str,
) -> None:
    monkeypatch.setenv("AUDIT_AGENTS_APP_DSN", acc_app_dsn)
    monkeypatch.setenv("CHILECOMPRA_DSN", acc_chilecompra_dsn)


@pytest_asyncio.fixture
async def acc_app_pool(acc_app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(acc_app_dsn)
    try:
        yield p
    finally:
        await p.close()


@pytest.fixture
def stub_toolbox_build_acc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub `audit_agents.toolbox.build_toolbox` with a no-I/O spy.

    Acceptance tests only provision the app + chilecompra fixture DBs;
    a real `_run_start` (post-toolbox-fix) also connects ministries /
    dipres and would fail with `InvalidCatalogNameError`. Acceptance
    tests assert on pipeline / CLI behaviour via a canned mock runner,
    not on toolbox wiring, so we short-circuit the toolbox build.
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


__all__ = [
    "acc_app_dsn",
    "acc_app_pool",
    "acc_chilecompra_dsn",
    "override_acc_dsns",
    "stub_toolbox_build_acc",
]
