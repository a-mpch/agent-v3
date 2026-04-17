"""``seed-fixtures --mode real`` must error loudly.

Seeding synthetic providers into a real upstream DB would corrupt
production. The command must refuse with a clear error message rather
than silently writing. Fixture mode remains the only legitimate mode
for ``seed-fixtures``.

"""

from __future__ import annotations

import pytest
from click.testing import CliRunner


@pytest.fixture(autouse=True)
def _stub_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Populate the Settings-required env so the CLI entrypoint loads."""
    monkeypatch.setenv("XAI_API_KEY", "test")
    monkeypatch.setenv("DEQUIENES_API_KEY", "test")
    monkeypatch.setenv("CHILECOMPRA_DSN", "postgresql://postgres:postgres@127.0.0.1:5435/stub")
    monkeypatch.setenv("MINISTRIES_DSN", "postgresql://postgres:postgres@127.0.0.1:5439/stub")
    monkeypatch.setenv("DIPRES_DSN", "postgresql://postgres:postgres@127.0.0.1:5440/stub")
    monkeypatch.setenv(
        "AUDIT_AGENTS_APP_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5435/app-stub",
    )


def test_seed_fixtures_with_real_mode_errors() -> None:
    """``seed-fixtures --mode real`` exits non-zero with a refusal message.

    The error must mention that seed-fixtures only makes sense in
    fixture mode — Click's default "No such option" is NOT acceptable
    (the flag must exist but refuse real mode explicitly).
    """
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(
        cli_main,
        ["seed-fixtures", "--providers", "2", "--mode", "real"],
        catch_exceptions=False,
    )
    assert result.exit_code != 0, result.output
    # The flag itself must be recognised (not "No such option"), and the
    # error must explain that seed-fixtures only makes sense in fixture mode.
    assert "No such option" not in result.output, (
        "CLI must accept --mode but refuse 'real' explicitly"
    )
    assert "fixture" in result.output.lower(), result.output
    assert "real" in result.output.lower(), result.output


def test_seed_fixtures_with_fixture_mode_allowed() -> None:
    """``seed-fixtures --mode fixture`` is accepted; command attempts to run.

    We don't care if the command ultimately succeeds (no DB configured),
    only that it does NOT exit on a ``--mode`` validation error. This
    proves the flag is wired; the test drives through the CLI parser up
    to the business logic.
    """
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(
        cli_main,
        ["seed-fixtures", "--providers", "1", "--mode", "fixture"],
        catch_exceptions=True,
    )
    # Anything but "No such option" is acceptable — connection failure is fine.
    assert "No such option" not in result.output, result.output
