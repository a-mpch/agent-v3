"""`audit-agents migrate --target <t>` CLI wiring.

Scopes:
* `--target app` applies all 9 app migrations against AUDIT_AGENTS_APP_DSN.
* `--target chilecompra` applies the chilecompra fixture DDL against
  CHILECOMPRA_DSN.
* `--target all` applies app + chilecompra + ministries + dipres.
* Re-run prints 'skipped' lines for already-applied files.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from click.testing import CliRunner
from pytest_postgresql import factories

# Allocate distinct Janitor DBs per target so each CLI test starts fresh.
mig_cli_app_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_app_migcli_test",
)
mig_cli_app_db = factories.postgresql("mig_cli_app_proc")

mig_cli_chilecompra_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="chilecompra_migcli_test",
)
mig_cli_chilecompra_db = factories.postgresql("mig_cli_chilecompra_proc")

mig_cli_ministries_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5439,
    user="postgres",
    password="postgres",
    dbname="ministries_migcli_test",
)
mig_cli_ministries_db = factories.postgresql("mig_cli_ministries_proc")

mig_cli_dipres_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5440,
    user="postgres",
    password="postgres",
    dbname="dipres_migcli_test",
)
mig_cli_dipres_db = factories.postgresql("mig_cli_dipres_proc")


def _dsn_of(db: object) -> str:
    info = db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest.fixture
def override_migrate_env(
    monkeypatch: pytest.MonkeyPatch,
    mig_cli_app_db: object,
    mig_cli_chilecompra_db: object,
    mig_cli_ministries_db: object,
    mig_cli_dipres_db: object,
) -> Iterator[None]:
    monkeypatch.setenv("AUDIT_AGENTS_APP_DSN", _dsn_of(mig_cli_app_db))
    monkeypatch.setenv("CHILECOMPRA_DSN", _dsn_of(mig_cli_chilecompra_db))
    monkeypatch.setenv("MINISTRIES_DSN", _dsn_of(mig_cli_ministries_db))
    monkeypatch.setenv("DIPRES_DSN", _dsn_of(mig_cli_dipres_db))
    yield


def test_migrate_app_applies_all_migrations(
    override_migrate_env: None,
    mig_cli_app_db: object,
) -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(cli_main, ["migrate", "--target", "app"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    # Expect at least one "applied:" line per migration file.
    assert "applied: 001_" in result.output
    assert "applied: 009_" in result.output

    # Verify DDL actually landed.
    with mig_cli_app_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
        tables = {row[0] for row in cur.fetchall()}
    for t in (
        "provider_jobs",
        "audit_results",
        "llm_cache",
        "harness_meters",
        "dipres_supplier_aliases",
        "supplier_rut_resolution_cache",
        "pipeline_state",
        "schema_migrations",
    ):
        assert t in tables, f"table {t} missing after migrate --target app"


def test_migrate_app_rerun_prints_skipped(
    override_migrate_env: None,
) -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    first = runner.invoke(cli_main, ["migrate", "--target", "app"], catch_exceptions=False)
    assert first.exit_code == 0
    second = runner.invoke(cli_main, ["migrate", "--target", "app"], catch_exceptions=False)
    assert second.exit_code == 0, second.output
    assert "skipped: 001_" in second.output
    assert "applied:" not in second.output


def test_migrate_target_all_applies_everything(
    override_migrate_env: None,
    mig_cli_app_db: object,
    mig_cli_chilecompra_db: object,
    mig_cli_ministries_db: object,
    mig_cli_dipres_db: object,
) -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(cli_main, ["migrate", "--target", "all"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    # Expect a marker per upstream.
    for label in ("fixture_chilecompra", "fixture_ministries", "fixture_dipres"):
        assert label in result.output, (
            f"expected fixture label '{label}' in output:\n{result.output}"
        )

    # chilecompra DDL actually applied.
    with mig_cli_chilecompra_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
        tables = {row[0] for row in cur.fetchall()}
    assert "purchase_orders" in tables, "chilecompra fixture DDL did not apply"


def test_migrate_unknown_target_errors(
    override_migrate_env: None,
) -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(cli_main, ["migrate", "--target", "bogus"], catch_exceptions=False)
    assert result.exit_code != 0
