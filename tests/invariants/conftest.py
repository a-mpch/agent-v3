"""Invariant test fixtures.

The DB-role test (`tests/invariants/test_db_roles.py`) ships with its
own isolated Postgres database on the chilecompra container. The
database is Janitor-managed per-test, so every invocation creates the
three DB roles from scratch — avoiding cross-test interference
with the shared `postgres` superuser's long-lived state.
"""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest
from psycopg import sql
from pytest_postgresql import factories

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
_ROLE_PASSWORDS = {
    "audit_migrator": f"test_{secrets.token_hex(16)}",
    "audit_app": f"test_{secrets.token_hex(16)}",
    "audit_reader": f"test_{secrets.token_hex(16)}",
}


inv_app_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_inv_phase10_test",
)
inv_app_db = factories.postgresql("inv_app_proc")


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
    "001_dipres_supplier_aliases.sql",
    "002_supplier_rut_resolution_cache.sql",
    "005_provider_jobs.sql",
    "003_pipeline_state.sql",
    "004_audit_results.sql",
    "006_harness_meters.sql",
    "007_llm_cache.sql",
    "008_pipeline_state_extend.sql",
)


@pytest.fixture
def seeded_inv_app_db(inv_app_db: object) -> object:
    """Apply the app migrations and roles migration."""
    with inv_app_db.cursor() as cur:  # type: ignore[attr-defined]
        for name in _APP_MIGRATIONS:
            path = MIGRATIONS_DIR / name
            assert path.exists(), f"missing migration: {path}"
            cur.execute(_read_up(path))
        roles_sql = MIGRATIONS_DIR / "009_roles.sql"
        assert roles_sql.exists(), f"missing migration: {roles_sql}"
        cur.execute(_read_up(roles_sql))
        for role, password in _ROLE_PASSWORDS.items():
            cur.execute(
                sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                    sql.Identifier(role),
                    sql.Literal(password),
                )
            )
    inv_app_db.commit()  # type: ignore[attr-defined]
    return inv_app_db


@pytest.fixture
def inv_app_dsn_postgres(seeded_inv_app_db: object) -> str:
    info = seeded_inv_app_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture
def inv_app_dsn_reader(seeded_inv_app_db: object) -> str:
    info = seeded_inv_app_db.info  # type: ignore[attr-defined]
    password = _ROLE_PASSWORDS["audit_reader"]
    return f"postgresql://audit_reader:{password}@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture
def inv_app_dsn_app(seeded_inv_app_db: object) -> str:
    info = seeded_inv_app_db.info  # type: ignore[attr-defined]
    password = _ROLE_PASSWORDS["audit_app"]
    return f"postgresql://audit_app:{password}@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture
def inv_app_dsn_migrator(seeded_inv_app_db: object) -> str:
    info = seeded_inv_app_db.info  # type: ignore[attr-defined]
    password = _ROLE_PASSWORDS["audit_migrator"]
    return f"postgresql://audit_migrator:{password}@{info.host}:{info.port}/{info.dbname}"
