"""Migration runner tests.

`audit_agents.migrations.apply_migrations` is the canonical gate that
turns an empty Postgres into a schema capable of hosting the
audit-agents harness. Tests target three regressions that would break
a fresh `just smoke` run:

1. A first call on an empty DB creates `schema_migrations` and applies
   every `*.sql` file in lexicographic order; the function returns the
   list of newly-applied names.
2. A second call on the same DB returns the empty list — idempotency.
3. A post-hoc `010_new.sql` added to the directory only applies the
   new file on the next run; earlier files stay skipped.
4. `target="chilecompra"` (or ministries / dipres) applies the
   tests/fixtures/schema/<target>.sql bootstrap file labelled as
   `fixture_<target>` in schema_migrations.

All tests drive a throwaway pytest-postgresql DB on the chilecompra
container.
"""

from __future__ import annotations

from pathlib import Path

import asyncpg
import pytest


@pytest.mark.asyncio
async def test_apply_all_migrations_creates_expected_tables(
    empty_app_pool: asyncpg.Pool,
    migrations_dir: Path,
) -> None:
    from audit_agents.migrations import apply_migrations

    applied = await apply_migrations(empty_app_pool, migrations_dir, target="app")

    assert len(applied) == 9, f"expected 9 migrations applied, got {len(applied)}: {applied}"
    assert applied == sorted(applied), "migrations must apply in lexicographic order"
    assert applied[0].startswith("001_")
    assert applied[-1].startswith("009_")

    expected_tables = {
        "provider_jobs",
        "audit_results",
        "llm_cache",
        "harness_meters",
        "dipres_supplier_aliases",
        "supplier_rut_resolution_cache",
        "pipeline_state",
        "schema_migrations",
    }
    async with empty_app_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
    present = {row["table_name"] for row in rows}
    missing = expected_tables - present
    assert not missing, f"tables missing after migrate --target app: {missing}"


@pytest.mark.asyncio
async def test_apply_migrations_is_idempotent(
    empty_app_pool: asyncpg.Pool,
    migrations_dir: Path,
) -> None:
    from audit_agents.migrations import apply_migrations

    first = await apply_migrations(empty_app_pool, migrations_dir, target="app")
    second = await apply_migrations(empty_app_pool, migrations_dir, target="app")

    assert len(first) == 9
    assert second == [], f"second call must be a no-op, got: {second}"


@pytest.mark.asyncio
async def test_apply_migrations_handles_new_trailing_file(
    empty_app_pool: asyncpg.Pool,
    migrations_dir: Path,
    tmp_path: Path,
) -> None:
    """Simulate a new migration landing AFTER an earlier run.

    We copy the 9 real migrations plus a synthetic `010_*.sql` into a
    tmp dir, apply 1-9 first (simulating the prior run), then apply
    with 010 included. Only the new file should be applied.
    """
    from audit_agents.migrations import apply_migrations

    # Stage-1 dir: the real 9 migrations, copied.
    stage1 = tmp_path / "stage1"
    stage1.mkdir()
    for p in sorted(migrations_dir.glob("*.sql")):
        (stage1 / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")

    first = await apply_migrations(empty_app_pool, stage1, target="app")
    assert len(first) == 9

    # Stage-2 dir: everything from stage1 + one new trailing file.
    stage2 = tmp_path / "stage2"
    stage2.mkdir()
    for p in sorted(stage1.glob("*.sql")):
        (stage2 / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    (stage2 / "010_new_marker.sql").write_text(
        "-- up:\nCREATE TABLE migrate_runner_probe (id INT);\n"
        "-- down:\nDROP TABLE migrate_runner_probe;\n",
        encoding="utf-8",
    )

    second = await apply_migrations(empty_app_pool, stage2, target="app")
    assert second == ["010_new_marker.sql"], f"only the new file should apply; got {second}"

    async with empty_app_pool.acquire() as conn:
        probe_exists = await conn.fetchval(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name='migrate_runner_probe'"
        )
    assert probe_exists == 1


@pytest.mark.asyncio
async def test_apply_migrations_target_fixture_upstream(
    empty_chilecompra_dsn: str,
    fixtures_schema_dir: Path,
    migrations_dir: Path,
) -> None:
    """target='chilecompra' applies tests/fixtures/schema/chilecompra.sql."""
    from audit_agents.migrations import apply_migrations

    pool = await asyncpg.create_pool(dsn=empty_chilecompra_dsn, min_size=1, max_size=2)
    assert pool is not None
    try:
        applied = await apply_migrations(pool, migrations_dir, target="chilecompra")

        assert "fixture_chilecompra" in applied, f"expected the fixture label, got {applied}"
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
            )
            present = {row["table_name"] for row in rows}
        assert "purchase_orders" in present
        assert "tenders" in present
        # schema_migrations must also exist and record the fixture label.
        async with pool.acquire() as conn:
            labels = [r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")]
        assert "fixture_chilecompra" in labels
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_apply_migrations_wraps_per_file_in_transaction(
    empty_app_pool: asyncpg.Pool,
    tmp_path: Path,
) -> None:
    """A file that errors mid-migration must leave the DB unchanged for THAT file.

    The runner applies each file in its own transaction so a failing
    migration does not leave half its DDL behind. We stage a file that
    creates one table successfully then references a non-existent table
    — PG should roll the whole file back.
    """
    from audit_agents.migrations import apply_migrations

    stage = tmp_path / "bad"
    stage.mkdir()
    (stage / "001_ok.sql").write_text(
        "-- up:\nCREATE TABLE ok_table (id INT);\n-- down:\nDROP TABLE ok_table;\n",
        encoding="utf-8",
    )
    (stage / "002_bad.sql").write_text(
        "-- up:\n"
        "CREATE TABLE should_rollback (id INT);\n"
        "INSERT INTO nonexistent_table VALUES (1);\n"
        "-- down:\n"
        "DROP TABLE should_rollback;\n",
        encoding="utf-8",
    )

    with pytest.raises(Exception):  # noqa: B017 — anything from asyncpg/postgres
        await apply_migrations(empty_app_pool, stage, target="app")

    async with empty_app_pool.acquire() as conn:
        ok_exists = await conn.fetchval(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name='ok_table'"
        )
        rolled_back = await conn.fetchval(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name='should_rollback'"
        )
    assert ok_exists == 1, "001_ok.sql should have committed before 002 failed"
    assert rolled_back is None, "002_bad.sql should have rolled back entirely"
