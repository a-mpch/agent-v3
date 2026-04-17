"""``audit-agents enqueue --mode {fixture,real}`` dispatch tests.

The enqueue command used to call ``ChilecompraRepo.list_top_providers``
directly (fixture-only). It now routes through the ConnectorFacade so
real-mode invocations pull from ``MinistriesRepo.list_providers_real``.

Precedence contract:
  1. ``--mode`` CLI flag (strongest).
  2. ``AUDIT_AGENTS_MODE`` env var.
  3. Default ``fixture`` (from Settings).

"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

# ---------------------------------------------------------------------------
# Spy helpers.
# ---------------------------------------------------------------------------


def _make_spy_facade(*, mode: str, providers: list[Any]) -> MagicMock:
    spy = MagicMock()
    spy.mode = mode
    spy.list_top_providers = AsyncMock(return_value=providers)
    return spy


def _make_async_repo() -> MagicMock:
    """Async connector double: connect/close/healthcheck all succeed."""
    repo = MagicMock()
    repo.connect = AsyncMock(return_value=None)
    repo.close = AsyncMock(return_value=None)
    repo.healthcheck = AsyncMock(return_value=None)
    return repo


def _stub_providers() -> list[Any]:
    """Duck-typed rows with a ``supplier_rut`` attribute — enough for enqueue."""
    return [
        SimpleNamespace(supplier_rut="11111111-1"),
        SimpleNamespace(supplier_rut="22222222-2"),
    ]


# ---------------------------------------------------------------------------
# 1. ``--mode fixture`` → chilecompra (fixture path).
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("override_cli_dsns")
def test_enqueue_fixture_mode_uses_chilecompra(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invoking ``enqueue --mode fixture`` dispatches via fixture mode."""
    from audit_agents import cli as cli_mod
    from audit_agents import toolbox as toolbox_mod

    captured: dict[str, Any] = {}
    facade = _make_spy_facade(mode="fixture", providers=_stub_providers())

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

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["enqueue", "--year", "2025", "--top", "2", "--mode", "fixture"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    facade.list_top_providers.assert_awaited_once_with(year=2025, top_n=2)
    assert captured["settings_mode"] == "fixture"


# ---------------------------------------------------------------------------
# 2. ``--mode real`` → ministries.list_providers_real (real path).
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("override_cli_dsns")
def test_enqueue_real_mode_uses_ministries_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invoking ``enqueue --mode real`` flips settings.audit_agents_mode to ``real``."""
    from audit_agents import cli as cli_mod
    from audit_agents import toolbox as toolbox_mod

    captured: dict[str, Any] = {}
    facade = _make_spy_facade(mode="real", providers=_stub_providers())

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

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["enqueue", "--year", "2025", "--top", "2", "--mode", "real"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    facade.list_top_providers.assert_awaited_once_with(year=2025, top_n=2)
    assert captured["settings_mode"] == "real"


# ---------------------------------------------------------------------------
# 3. No ``--mode`` flag + AUDIT_AGENTS_MODE=real → real mode inherited.
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("override_cli_dsns")
def test_enqueue_mode_defaults_to_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ``--mode``, the CLI inherits settings.audit_agents_mode from env."""
    from audit_agents import cli as cli_mod
    from audit_agents import toolbox as toolbox_mod

    monkeypatch.setenv("AUDIT_AGENTS_MODE", "real")

    captured: dict[str, Any] = {}
    facade = _make_spy_facade(mode="real", providers=_stub_providers())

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

    runner = CliRunner()
    result = runner.invoke(
        cli_mod.main,
        ["enqueue", "--year", "2025", "--top", "2"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert captured["settings_mode"] == "real"
    facade.list_top_providers.assert_awaited_once_with(year=2025, top_n=2)
