"""`Settings.audit_agents_mode` literal field.

Real-data mode flips connector behaviour via a single setting that
cascades into the ConnectorFacade + CLI ``--mode`` flag. This file
pins the Settings contract:

1. Default is ``"fixture"`` so existing smokes keep passing.
2. ``"real"`` is accepted (the only other valid value).
3. Unknown strings raise a ValidationError — the ``Literal`` type must
   not degrade to ``str``.

"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from audit_agents.config import Settings

# ---------------------------------------------------------------------------
# Helper: scrub every env var Settings cares about + every mode override.
# ---------------------------------------------------------------------------

_ENV_KEYS = (
    "XAI_API_KEY",
    "DEQUIENES_API_KEY",
    "CHILECOMPRA_DSN",
    "MINISTRIES_DSN",
    "DIPRES_DSN",
    "DIPRES_DB_URL",
    "AUDIT_AGENTS_MODE",
    "AUDIT_AGENTS_TRACING",
)


def _scrub_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _set_base_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """Populate every required field except AUDIT_AGENTS_MODE."""
    monkeypatch.setenv("XAI_API_KEY", "sk-x")
    monkeypatch.setenv("DEQUIENES_API_KEY", "dq-y")
    monkeypatch.setenv(
        "CHILECOMPRA_DSN", "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra"
    )
    monkeypatch.setenv("MINISTRIES_DSN", "postgresql://postgres:postgres@127.0.0.1:5439/ministries")
    monkeypatch.setenv("DIPRES_DSN", "postgresql://postgres:postgres@127.0.0.1:5440/dipres")


def test_audit_agents_mode_defaults_to_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Unset env + no .env → default ``"fixture"`` (fixture mode stays the default)."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.audit_agents_mode == "fixture"


def test_audit_agents_mode_accepts_real(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """``AUDIT_AGENTS_MODE=real`` populates the field (used by app.real.env)."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)
    monkeypatch.setenv("AUDIT_AGENTS_MODE", "real")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.audit_agents_mode == "real"


def test_audit_agents_mode_rejects_unknown_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Any value other than ``fixture`` / ``real`` must be rejected."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)
    monkeypatch.setenv("AUDIT_AGENTS_MODE", "production")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]
