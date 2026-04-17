"""`audit-agents seed-fixtures --providers N [--year Y]` CLI tests.

Seeds N synthetic providers across the three upstream DBs:

* chilecompra: N providers x 3-10 purchase_orders
* ministries:  N providers x 1-2 ubo_paths
* dipres:      N providers x 1 transfer

RUTs are generated deterministically starting at `10000001-K` so
re-runs produce the same payload; `ON CONFLICT DO NOTHING` on PKs
makes the command idempotent.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from click.testing import CliRunner
from pytest_postgresql import factories

# Distinct Janitor DBs per target for each test — the SQL in
# `tests/fixtures/schema/*.sql` bootstraps the upstream DDL.
seed_cli_app_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_app_seedcli_test",
)
seed_cli_app_db = factories.postgresql("seed_cli_app_proc")

seed_chilecompra_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="chilecompra_seedcli_test",
)
seed_chilecompra_db = factories.postgresql("seed_chilecompra_proc")

seed_ministries_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5439,
    user="postgres",
    password="postgres",
    dbname="ministries_seedcli_test",
)
seed_ministries_db = factories.postgresql("seed_ministries_proc")

seed_dipres_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5440,
    user="postgres",
    password="postgres",
    dbname="dipres_seedcli_test",
)
seed_dipres_db = factories.postgresql("seed_dipres_proc")


def _dsn_of(db: object) -> str:
    info = db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture
def seeded_upstreams(
    seed_chilecompra_db: object,
    seed_ministries_db: object,
    seed_dipres_db: object,
) -> tuple[object, object, object]:
    """Apply the fixture DDL to each upstream DB (empty tables ready to seed)."""
    from pathlib import Path

    fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "schema"

    # chilecompra + ministries + dipres fixture SQLs include INSERTs;
    # the seed-fixtures command must be able to run on already-seeded
    # upstreams without colliding (ON CONFLICT DO NOTHING). We apply
    # just the DDL portion by stripping INSERT lines — the migration
    # runner path in production handles this for us via
    # `audit-agents migrate --target all`, but for the isolated CLI
    # test we need DDL without the fixture rows.
    for db, name in (
        (seed_chilecompra_db, "chilecompra.sql"),
        (seed_ministries_db, "ministries.sql"),
        (seed_dipres_db, "dipres.sql"),
    ):
        sql_text = (fixtures / name).read_text(encoding="utf-8")
        # Drop every INSERT statement so the seed CLI faces empty tables.
        filtered = _strip_inserts(sql_text)
        with db.cursor() as cur:  # type: ignore[attr-defined]
            cur.execute(filtered)
        db.commit()  # type: ignore[attr-defined]
    return seed_chilecompra_db, seed_ministries_db, seed_dipres_db


def _strip_inserts(sql: str) -> str:
    """Remove INSERT blocks (preserves every non-INSERT statement)."""
    out: list[str] = []
    in_insert = False
    for line in sql.splitlines():
        stripped = line.strip().upper()
        if stripped.startswith("INSERT"):
            in_insert = True
        if not in_insert:
            out.append(line)
        if in_insert and line.rstrip().endswith(";"):
            in_insert = False
    return "\n".join(out)


@pytest.fixture
def override_seed_env(
    monkeypatch: pytest.MonkeyPatch,
    seed_cli_app_db: object,
    seeded_upstreams: tuple[object, object, object],
) -> Iterator[None]:
    chilecompra_db, ministries_db, dipres_db = seeded_upstreams
    monkeypatch.setenv("AUDIT_AGENTS_APP_DSN", _dsn_of(seed_cli_app_db))
    monkeypatch.setenv("CHILECOMPRA_DSN", _dsn_of(chilecompra_db))
    monkeypatch.setenv("MINISTRIES_DSN", _dsn_of(ministries_db))
    monkeypatch.setenv("DIPRES_DSN", _dsn_of(dipres_db))
    yield


def test_seed_fixtures_inserts_n_providers(
    override_seed_env: None,
    seeded_upstreams: tuple[object, object, object],
) -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(
        cli_main,
        ["seed-fixtures", "--providers", "3", "--year", "2025"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    chilecompra_db, ministries_db, dipres_db = seeded_upstreams

    # 3 distinct suppliers in purchase_orders.
    with chilecompra_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute("SELECT COUNT(DISTINCT supplier_rut) FROM purchase_orders")
        distinct_suppliers = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM purchase_orders")
        total_orders = cur.fetchone()[0]
    assert distinct_suppliers == 3, f"expected 3 suppliers, got {distinct_suppliers}"
    assert total_orders >= 3, f"expected >= 3 orders, got {total_orders}"

    # 3 ubo_paths rows (one per supplier minimum).
    with ministries_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute("SELECT COUNT(DISTINCT supplier_rut) FROM ubo_paths")
        ministries_suppliers = cur.fetchone()[0]
    assert ministries_suppliers == 3, (
        f"expected 3 suppliers in ubo_paths, got {ministries_suppliers}"
    )

    # 3 transfers in cartera (one per supplier).
    with dipres_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute("SELECT COUNT(DISTINCT counterpart_rut) FROM cartera")
        dipres_suppliers = cur.fetchone()[0]
    assert dipres_suppliers == 3, f"expected 3 suppliers in cartera, got {dipres_suppliers}"


def test_seed_fixtures_is_idempotent(
    override_seed_env: None,
    seeded_upstreams: tuple[object, object, object],
) -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    first = runner.invoke(cli_main, ["seed-fixtures", "--providers", "2"], catch_exceptions=False)
    assert first.exit_code == 0, first.output
    second = runner.invoke(cli_main, ["seed-fixtures", "--providers", "2"], catch_exceptions=False)
    assert second.exit_code == 0, second.output

    chilecompra_db, _, _ = seeded_upstreams
    with chilecompra_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute("SELECT COUNT(DISTINCT supplier_rut) FROM purchase_orders")
        n = cur.fetchone()[0]
    assert n == 2, f"second run must not duplicate providers; got {n}"


def test_seed_fixtures_prints_per_db_counts(
    override_seed_env: None,
    seeded_upstreams: tuple[object, object, object],
) -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(cli_main, ["seed-fixtures", "--providers", "2"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert "chilecompra" in result.output.lower()
    assert "ministries" in result.output.lower()
    assert "dipres" in result.output.lower()
