"""Phase-deploy migration runner test fixtures.

The migration-runner tests need a truly empty Postgres DB so
`apply_migrations` can create `schema_migrations` itself and then
walk the 001-009 chain end-to-end. We therefore allocate a fresh
Janitor-managed DB on the chilecompra container and return its DSN
as an asyncpg-ready connection string.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from pytest_postgresql import factories

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "schema"


migrations_app_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_app_migrunner_test",
)
migrations_app_db = factories.postgresql("migrations_app_proc")


@pytest.fixture
def empty_app_dsn(migrations_app_db: object) -> str:
    """DSN for a Janitor-provisioned empty DB on the chilecompra container."""
    info = migrations_app_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest_asyncio.fixture
async def empty_app_pool(empty_app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    """Writable asyncpg pool against the empty DB."""
    pool = await asyncpg.create_pool(dsn=empty_app_dsn, min_size=1, max_size=2)
    assert pool is not None
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture
def migrations_dir() -> Path:
    return MIGRATIONS_DIR


@pytest.fixture
def fixtures_schema_dir() -> Path:
    return FIXTURES_DIR


# Also expose fresh per-target fixture DBs for the `--target all` path.
migrations_chilecompra_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="chilecompra_migrunner_test",
)
migrations_chilecompra_db = factories.postgresql("migrations_chilecompra_proc")


@pytest.fixture
def empty_chilecompra_dsn(migrations_chilecompra_db: object) -> str:
    info = migrations_chilecompra_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"
