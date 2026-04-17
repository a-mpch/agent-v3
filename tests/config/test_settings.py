"""Settings (pydantic-settings) contract tests.

Covers secrets handling, default-off tracing, and resource-limit defaults
(resource-limit defaults).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from audit_agents.config import Settings

# ---------------------------------------------------------------------------
# Helper: scrub every variable `Settings` cares about so a test starts clean.
# We do NOT rely on `.env` loading here — the settings contract is "fails loudly
# when required keys are missing".
# ---------------------------------------------------------------------------

_ENV_KEYS = (
    "XAI_API_KEY",
    "DEQUIENES_API_KEY",
    "CHILECOMPRA_DSN",
    "MINISTRIES_DSN",
    "DIPRES_DSN",
    "AUDIT_AGENTS_TRACING",
    "DAILY_CAP_USD",
    "PER_PROVIDER_CAP_USD",
)


def _scrub_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_settings_rejects_missing_required_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Instantiating Settings() with no env and no .env must raise."""
    _scrub_env(monkeypatch)
    # Force the Settings loader to look at an empty dir so our local `.env`
    # does not satisfy the required fields.
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_settings_parses_secretstr_keys(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """XAI/DQ keys are SecretStr; repr/str must not leak the value."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XAI_API_KEY", "sk-xxx-unique-secret-token")
    monkeypatch.setenv("DEQUIENES_API_KEY", "dq-yyy-unique-secret-token")
    monkeypatch.setenv(
        "CHILECOMPRA_DSN", "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra"
    )
    monkeypatch.setenv("MINISTRIES_DSN", "postgresql://postgres:postgres@127.0.0.1:5439/ministries")
    monkeypatch.setenv("DIPRES_DSN", "postgresql://postgres:postgres@127.0.0.1:5440/dipres")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.xai_api_key.get_secret_value() == "sk-xxx-unique-secret-token"
    assert settings.dequienes_api_key.get_secret_value() == "dq-yyy-unique-secret-token"

    # SecretStr must redact when coerced to str / repr — the raw value must
    # not appear in any stringification of the Settings instance.
    rendered = repr(settings) + " " + str(settings)
    assert "sk-xxx-unique-secret-token" not in rendered
    assert "dq-yyy-unique-secret-token" not in rendered


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Default resource limits and tracing settings hold when env omits them."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XAI_API_KEY", "sk-x")
    monkeypatch.setenv("DEQUIENES_API_KEY", "dq-y")
    monkeypatch.setenv(
        "CHILECOMPRA_DSN", "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra"
    )
    monkeypatch.setenv("MINISTRIES_DSN", "postgresql://postgres:postgres@127.0.0.1:5439/ministries")
    monkeypatch.setenv("DIPRES_DSN", "postgresql://postgres:postgres@127.0.0.1:5440/dipres")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.daily_cap_usd == Decimal("100")
    assert settings.per_provider_cap_usd == Decimal("1.50")
    assert settings.audit_agents_tracing is False
