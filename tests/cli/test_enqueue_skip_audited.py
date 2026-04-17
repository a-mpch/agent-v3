"""Tests for ``audit-agents enqueue --skip-audited``.

The flag filters out supplier_ruts that already have an ``audit_results``
row for the requested fiscal_year. Operators want to drain providers
51-100 by spend after the first 50 have already been audited.

Behavioural contract:

  * ``--skip-audited`` (no arg, boolean flag, default ``false``).
  * When set: the CLI fetches ``top_n * SKIP_AUDITED_OVERSAMPLE_FACTOR``
    providers (3x oversample), filters out already-audited RUTs (set
    membership via ``normalize_rut``), slices to ``top_n``.
  * If < ``top_n`` unaudited providers are found, emit a warning on
    stderr and enqueue what we have.
  * Print a one-line summary: ``filtered=X already-audited; enqueueing=Y new``.
  * Without the flag: legacy behaviour — no filtering, no oversample.

"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from click.testing import CliRunner

# ---------------------------------------------------------------------------
# Helpers — spy facade + toolbox stub shared with test_enqueue_mode.
# ---------------------------------------------------------------------------


def _make_async_repo() -> MagicMock:
    repo = MagicMock()
    repo.connect = AsyncMock(return_value=None)
    repo.close = AsyncMock(return_value=None)
    repo.healthcheck = AsyncMock(return_value=None)
    return repo


def _make_facade_returning(providers: list[Any]) -> MagicMock:
    """Facade whose ``list_top_providers`` returns the given list verbatim.

    The real facade honours ``top_n``; for test purposes we ignore it
    and return the canned list — the test controls the oversample via
    the length of this list.
    """
    spy = MagicMock()
    spy.list_top_providers = AsyncMock(return_value=providers)
    return spy


def _install_fake_toolbox(
    monkeypatch: pytest.MonkeyPatch,
    *,
    facade: MagicMock,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    from audit_agents import toolbox as toolbox_mod

    def _fake_build_toolbox(settings: Any, **kwargs: Any) -> Any:
        captured["settings_mode"] = getattr(settings, "audit_agents_mode", None)
        return SimpleNamespace(
            chilecompra=_make_async_repo(),
            ministries=_make_async_repo(),
            dipres=_make_async_repo(),
            dequienes=MagicMock(),
            dq_bucket=MagicMock(),
            cache=MagicMock(),
            alias_repo=None,
            facade=facade,
        )

    monkeypatch.setattr(toolbox_mod, "build_toolbox", _fake_build_toolbox)
    return captured


async def _seed_audit_result(
    dsn: str,
    *,
    supplier_rut: str,
    fiscal_year: int,
) -> None:
    conn = await asyncpg.connect(dsn=dsn)
    try:
        await conn.execute(
            """
            INSERT INTO audit_results (
                audit_run_id, supplier_rut, fiscal_year, aggregate_severity
            )
            VALUES ($1, $2, $3, $4)
            """,
            uuid.uuid4(),
            supplier_rut,
            fiscal_year,
            "LOW",
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 1. Skip-audited filters the already-audited RUTs out of the insert.
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("override_cli_dsns")
async def test_skip_audited_filters_already_audited_ruts(
    monkeypatch: pytest.MonkeyPatch,
    cli_app_dsn: str,
    cli_chilecompra_dsn: str,
) -> None:
    """Seed 3 audited RUTs. Facade returns 5 providers (3 audited + 2 new).
    ``enqueue --top 2 --skip-audited`` inserts exactly the 2 unaudited ones.
    """
    from audit_agents import cli as cli_mod

    # Seed 3 RUTs in audit_results for 2025.
    for rut in ("11111111-1", "22222222-2", "33333333-3"):
        await _seed_audit_result(cli_app_dsn, supplier_rut=rut, fiscal_year=2025)

    # Facade returns 5 providers (3 audited + 2 new). The CLI should
    # oversample and slice to top_n=2 new ones.
    providers = [
        SimpleNamespace(supplier_rut="11111111-1"),  # audited
        SimpleNamespace(supplier_rut="22222222-2"),  # audited
        SimpleNamespace(supplier_rut="33333333-3"),  # audited
        SimpleNamespace(supplier_rut="44444444-4"),  # NEW
        SimpleNamespace(supplier_rut="55555555-5"),  # NEW
    ]
    facade = _make_facade_returning(providers)
    _install_fake_toolbox(monkeypatch, facade=facade)

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["enqueue", "--year", "2025", "--top", "2", "--skip-audited"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    # Exactly the 2 new RUTs should be inserted.
    conn = await asyncpg.connect(dsn=cli_app_dsn)
    try:
        rows = await conn.fetch("SELECT supplier_rut FROM provider_jobs ORDER BY supplier_rut")
    finally:
        await conn.close()
    enqueued = [row["supplier_rut"] for row in rows]
    assert enqueued == ["44444444-4", "55555555-5"], enqueued


# ---------------------------------------------------------------------------
# 2. Warning + best-effort enqueue when not enough unaudited providers exist.
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("override_cli_dsns")
async def test_skip_audited_warns_when_insufficient_unaudited(
    monkeypatch: pytest.MonkeyPatch,
    cli_app_dsn: str,
    cli_chilecompra_dsn: str,
) -> None:
    """10 providers total, 8 already audited → ``--top 5 --skip-audited``
    warns on stderr and enqueues the 2 available.
    """
    from audit_agents import cli as cli_mod

    # All 10 RUTs must be syntactically valid Chilean RUTs (normalize_rut
    # requires a valid modulo-11 DV). The first 8 end up seeded into
    # audit_results, the last 2 remain as genuinely unaudited providers.
    audited = [
        "11111111-1",
        "22222222-2",
        "33333333-3",
        "44444444-4",
        "55555555-5",
        "66666666-6",
        "77777777-7",
        "88888888-8",
    ]
    unaudited = ["99999999-9", "12345678-5"]
    for rut in audited:
        await _seed_audit_result(cli_app_dsn, supplier_rut=rut, fiscal_year=2025)

    providers = [SimpleNamespace(supplier_rut=r) for r in audited + unaudited]
    facade = _make_facade_returning(providers)
    _install_fake_toolbox(monkeypatch, facade=facade)

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["enqueue", "--year", "2025", "--top", "5", "--skip-audited"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    # Warning text on stderr (Click 8.3 exposes .stderr separately even
    # when mix_stderr is not configurable).
    assert "warning" in result.stderr.lower(), result.stderr
    assert "unaudited" in result.stderr.lower(), result.stderr

    # Only the 2 truly-unaudited RUTs got enqueued.
    conn = await asyncpg.connect(dsn=cli_app_dsn)
    try:
        count = await conn.fetchval("SELECT COUNT(*) FROM provider_jobs")
    finally:
        await conn.close()
    assert count == 2, count


# ---------------------------------------------------------------------------
# 3. Filter-summary print — the one-line summary appears on stdout.
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("override_cli_dsns")
async def test_skip_audited_prints_filter_summary(
    monkeypatch: pytest.MonkeyPatch,
    cli_app_dsn: str,
    cli_chilecompra_dsn: str,
) -> None:
    """The summary line ``filtered=X already-audited; enqueueing=Y new``
    appears on stdout when the flag is used.
    """
    from audit_agents import cli as cli_mod

    for rut in ("11111111-1", "22222222-2"):
        await _seed_audit_result(cli_app_dsn, supplier_rut=rut, fiscal_year=2025)

    providers = [
        SimpleNamespace(supplier_rut="11111111-1"),  # audited
        SimpleNamespace(supplier_rut="22222222-2"),  # audited
        SimpleNamespace(supplier_rut="33333333-3"),  # NEW
        SimpleNamespace(supplier_rut="44444444-4"),  # NEW
    ]
    facade = _make_facade_returning(providers)
    _install_fake_toolbox(monkeypatch, facade=facade)

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["enqueue", "--year", "2025", "--top", "2", "--skip-audited"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    # Summary line shape — "filtered=X already-audited; enqueueing=Y new".
    assert "filtered=" in result.output, result.output
    assert "already-audited" in result.output, result.output
    assert "enqueueing=" in result.output, result.output


# ---------------------------------------------------------------------------
# 4. Without the flag — legacy behaviour, no filtering, no oversample.
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("override_cli_dsns")
async def test_skip_audited_default_false_preserves_legacy_behavior(
    monkeypatch: pytest.MonkeyPatch,
    cli_app_dsn: str,
    cli_chilecompra_dsn: str,
) -> None:
    """Without ``--skip-audited``, enqueue behaves exactly as pre-flag:
    all top-N RUTs are inserted including any already-audited ones.
    """
    from audit_agents import cli as cli_mod

    await _seed_audit_result(cli_app_dsn, supplier_rut="11111111-1", fiscal_year=2025)

    providers = [
        SimpleNamespace(supplier_rut="11111111-1"),  # audited, but no flag
        SimpleNamespace(supplier_rut="22222222-2"),  # unaudited
    ]
    facade = _make_facade_returning(providers)
    _install_fake_toolbox(monkeypatch, facade=facade)

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["enqueue", "--year", "2025", "--top", "2"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output

    # Both RUTs should be enqueued (legacy behaviour — flag off).
    conn = await asyncpg.connect(dsn=cli_app_dsn)
    try:
        rows = await conn.fetch("SELECT supplier_rut FROM provider_jobs ORDER BY supplier_rut")
    finally:
        await conn.close()
    enqueued = [row["supplier_rut"] for row in rows]
    assert enqueued == ["11111111-1", "22222222-2"], enqueued

    # Legacy path must NOT emit the filter-summary line.
    assert "filtered=" not in result.output, result.output
    # Facade must have been called with exactly top_n (no oversample).
    facade.list_top_providers.assert_awaited_once_with(year=2025, top_n=2)
