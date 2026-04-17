"""Agent-support migrations apply cleanly against a fresh Postgres.

Two migrations are applied here:

- `migrations/001_dipres_supplier_aliases.sql` — supplier alias table.
- `migrations/002_supplier_rut_resolution_cache.sql` — supplier RUT cache.

Until the real migration runner is used here, the tests read each
migration's SQL file, execute it against a pytest-postgresql DB, and
assert:

1. the expected table exists;
2. the expected columns exist (guard against future `ALTER TABLE` drift);
3. a smoke INSERT inside an explicit transaction rolls back cleanly
   (proves the table is writable and that the migration left no stray
   constraints the rollback would hit).

We use the `dipres_db` fixture because it already runs against a fresh
Postgres and survives test isolation via `pytest-postgresql`'s Janitor.
"""

from __future__ import annotations

from pathlib import Path

import pytest

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def _read_up_section(path: Path) -> str:
    """Return the SQL to apply — everything before `-- down:` if present.

    Our two migrations use a single-file format:

        -- up:
        CREATE TABLE ...;
        -- down:
        DROP TABLE ...;

    The up-section is defined as "everything after `-- up:` up to but not
    including `-- down:`". If no markers are present, the whole file is
    the up-section (defensive fallback — lets the test run even if the
    author hasn't added the down marker yet).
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


def _read_down_section(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    down_idx = next(
        (i for i, line in enumerate(lines) if line.strip().lower().startswith("-- down:")),
        None,
    )
    if down_idx is None:
        return ""
    return "\n".join(lines[down_idx + 1 :])


def _apply(conn: object, sql: str) -> None:
    if not sql.strip():
        return
    with conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(sql)
    conn.commit()  # type: ignore[attr-defined]


def _table_columns(conn: object, table: str) -> set[str]:
    with conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s",
            (table,),
        )
        return {row[0] for row in cur.fetchall()}


def test_dipres_supplier_aliases_migration_applies(dipres_db: object) -> None:
    """Alias table carries canonical_rut, counterpart RUT, source, and confidence."""
    migration = MIGRATIONS_DIR / "001_dipres_supplier_aliases.sql"
    assert migration.exists(), f"missing migration: {migration}"

    _apply(dipres_db, _read_up_section(migration))

    cols = _table_columns(dipres_db, "dipres_supplier_aliases")
    assert "canonical_rut" in cols
    assert "allowed_counterpart_rut" in cols
    assert "source" in cols
    assert "confidence" in cols
    assert "notes" in cols
    assert "created_at" in cols


def test_dipres_supplier_aliases_accepts_seed_row(dipres_db: object) -> None:
    """Writable check — insert + rollback proves DDL didn't break DML."""
    migration = MIGRATIONS_DIR / "001_dipres_supplier_aliases.sql"
    _apply(dipres_db, _read_up_section(migration))

    with dipres_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(
            "INSERT INTO dipres_supplier_aliases "
            "(canonical_rut, allowed_counterpart_rut, source, confidence, notes) "
            "VALUES (%s, %s, %s, %s, %s)",
            ("76000001K", "77888999K", "human_review", 1.00, "factoring assignee"),
        )
        cur.execute("SELECT COUNT(*) FROM dipres_supplier_aliases")
        assert cur.fetchone()[0] == 1
    # Rollback — proves we're inside a transaction the DDL didn't leave dirty.
    dipres_db.rollback()  # type: ignore[attr-defined]


def test_supplier_rut_resolution_cache_migration_applies(dipres_db: object) -> None:
    """Cache table carries every waterfall-output field."""
    migration = MIGRATIONS_DIR / "002_supplier_rut_resolution_cache.sql"
    assert migration.exists(), f"missing migration: {migration}"

    _apply(dipres_db, _read_up_section(migration))

    cols = _table_columns(dipres_db, "supplier_rut_resolution_cache")
    assert "supplier_name_norm" in cols
    assert "resolved_rut" in cols
    assert "confidence" in cols
    assert "method" in cols
    assert "candidates_considered" in cols
    assert "resolved_at" in cols


def test_supplier_rut_resolution_cache_primary_key(dipres_db: object) -> None:
    """`supplier_name_norm` is PRIMARY KEY — duplicate insert must fail."""
    migration = MIGRATIONS_DIR / "002_supplier_rut_resolution_cache.sql"
    _apply(dipres_db, _read_up_section(migration))

    with dipres_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(
            "INSERT INTO supplier_rut_resolution_cache "
            "(supplier_name_norm, resolved_rut, confidence, method, candidates_considered) "
            "VALUES (%s, %s, %s, %s, %s)",
            ("EJEMPLO SPA", "76.000.001-K", 0.85, "dq_exact", 1),
        )
    dipres_db.commit()  # type: ignore[attr-defined]

    import psycopg

    with (
        pytest.raises(psycopg.errors.UniqueViolation),
        dipres_db.cursor() as cur,  # type: ignore[attr-defined]
    ):
        cur.execute(
            "INSERT INTO supplier_rut_resolution_cache "
            "(supplier_name_norm, resolved_rut, confidence, method, "
            "candidates_considered) VALUES (%s, %s, %s, %s, %s)",
            ("EJEMPLO SPA", "77.000.002-K", 0.90, "dq_exact", 1),
        )
    dipres_db.rollback()  # type: ignore[attr-defined]


def test_both_migrations_have_down_sections() -> None:
    """Every migration must be reversible — a down-section is mandatory."""
    for name in (
        "001_dipres_supplier_aliases.sql",
        "002_supplier_rut_resolution_cache.sql",
    ):
        down = _read_down_section(MIGRATIONS_DIR / name)
        assert "DROP TABLE" in down.upper(), f"{name} missing DROP TABLE in down section"
