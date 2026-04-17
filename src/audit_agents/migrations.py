"""Migration runner for app and fixture database schemas.

`apply_migrations(pool, migrations_dir, *, target)` is the single
public entry point. It:

1. Creates a `schema_migrations (name TEXT PK, applied_at TIMESTAMPTZ)`
   bookkeeping table on first run if absent.
2. For `target='app'`, reads every `*.sql` file from `migrations_dir`
   in lexicographic order and applies any that is not already recorded
   in `schema_migrations`.
3. For `target='chilecompra'|'ministries'|'dipres'`, applies the
   matching `tests/fixtures/schema/<target>.sql` bootstrap DDL (one
   file, labelled `fixture_<target>` in `schema_migrations`). This is
   the upstream-DB seeding path used by `just migrate --target all`
   when the three upstream Postgres containers start empty.
4. Wraps each file in its own transaction so a mid-file error rolls
   back only the offending migration.

The returned list is the ordered set of migration names that were
NEWLY applied by the call. A re-run against the same DB returns
`[]`.

App-owned tables must exist before the CLI opens its first write-capable
asyncpg pool; the runner is what creates them outside the test fixtures.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import asyncpg

Target = Literal["app", "chilecompra", "ministries", "dipres"]

_UPSTREAM_TARGETS: frozenset[str] = frozenset({"chilecompra", "ministries", "dipres"})


_CREATE_SCHEMA_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    name       TEXT        PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _read_up_section(path: Path) -> str:
    """Return the up-section of a migration file.

    Files follow the `-- up:` / `-- down:` convention. Everything
    between the two markers is the up-section; if there is no down
    marker, the entire file is applied. Raw files without any markers
    are applied as-is (used by the upstream fixture seeds).
    """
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


async def _already_applied(conn: asyncpg.Connection, name: str) -> bool:
    row = await conn.fetchrow("SELECT 1 FROM schema_migrations WHERE name = $1", name)
    return row is not None


async def _record_applied(conn: asyncpg.Connection, name: str) -> None:
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT (name) DO NOTHING",
        name,
    )


async def _apply_one(pool: asyncpg.Pool, name: str, sql: str) -> None:
    """Apply a single migration inside its own transaction.

    The INSERT into `schema_migrations` rides in the same transaction
    so a mid-file error rolls the bookkeeping back too — preventing
    the runner from skipping a half-applied file on the next run.
    """
    if not sql.strip():
        # Empty up-section — still record the name so it is marked done.
        async with pool.acquire() as conn, conn.transaction():
            await _record_applied(conn, name)
        return
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(sql)
        await _record_applied(conn, name)


def _fixture_sql_path(migrations_dir: Path, target: str) -> Path:
    """Resolve the upstream fixture schema file.

    The fixture bootstrap DDL lives at
    `tests/fixtures/schema/<target>.sql`. We locate it relative to the
    repo root, which is `migrations_dir.parent` in all supported
    layouts (source checkout + docker image both ship `migrations/`
    and `tests/fixtures/schema/` as siblings under the same root).
    """
    repo_root = migrations_dir.resolve().parent
    return repo_root / "tests" / "fixtures" / "schema" / f"{target}.sql"


async def apply_migrations(
    pool: asyncpg.Pool,
    migrations_dir: Path,
    *,
    target: Target,
) -> list[str]:
    """Apply pending migrations against `pool`; return the newly-applied names.

    Parameters
    ----------
    pool
        asyncpg pool pointing at the target database. Must be writable.
    migrations_dir
        Directory containing `NNN_*.sql` files. For the upstream
        targets this is still the canonical `migrations/` directory —
        we only use it to locate the repo root.
    target
        One of 'app', 'chilecompra', 'ministries', 'dipres'. See the
        module docstring.

    Returns
    -------
    list[str]
        The migration file names (app) or fixture labels (upstream)
        that were applied on this invocation, in apply order. An empty
        list on a no-op re-run.
    """
    # 1. Ensure bookkeeping table exists. This is idempotent; DDL
    #    auto-commits so no explicit transaction is needed.
    async with pool.acquire() as conn:
        await conn.execute(_CREATE_SCHEMA_MIGRATIONS_SQL)

    applied: list[str] = []

    if target == "app":
        files = sorted(migrations_dir.glob("*.sql"), key=lambda p: p.name)
        for path in files:
            async with pool.acquire() as conn:
                if await _already_applied(conn, path.name):
                    continue
            sql = _read_up_section(path)
            await _apply_one(pool, path.name, sql)
            applied.append(path.name)
        return applied

    if target in _UPSTREAM_TARGETS:
        label = f"fixture_{target}"
        fixture_path = _fixture_sql_path(migrations_dir, target)
        async with pool.acquire() as conn:
            if await _already_applied(conn, label):
                return []
        if not fixture_path.exists():
            raise FileNotFoundError(
                f"upstream fixture schema not found for target={target!r}: {fixture_path}"
            )
        sql = fixture_path.read_text(encoding="utf-8")
        await _apply_one(pool, label, sql)
        return [label]

    raise ValueError(
        f"unknown migration target {target!r}; "
        "expected one of: app, chilecompra, ministries, dipres"
    )


__all__ = ["Target", "apply_migrations"]
