"""`Settings.dipres_dsn` must accept `DIPRES_DB_URL` as an alias.

Some environments expose the DIPRES database URL as `DIPRES_DB_URL` instead
of `DIPRES_DSN`. pydantic-settings' `AliasChoices` resolves the field from
whichever name is present, preferring the canonical one.

Contract:

1. Canonical `DIPRES_DSN` still works (no regression on fixture mode).
    2. Alias `DIPRES_DB_URL` populates the same field.
3. When both are set, the canonical wins (explicit over alias).
4. When neither is set, the field falls back to its default empty string
   — the existing config tests rely on `DIPRES_DSN` being required and we
   preserve that exact behaviour via pydantic's own required/default
   inference: making the field default to `""` without a required marker
   would be a regression; instead the current design *requires* the field
   unless an alias supplies it. So this test asserts that **some value
   from the alias satisfies the required-field constraint** — the empty-
   default variant is not introduced here.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from audit_agents.config import Settings

_ENV_KEYS = (
    "XAI_API_KEY",
    "DEQUIENES_API_KEY",
    "CHILECOMPRA_DSN",
    "MINISTRIES_DSN",
    "DIPRES_DSN",
    "DIPRES_DB_URL",
    "AUDIT_AGENTS_TRACING",
    "DAILY_CAP_USD",
    "PER_PROVIDER_CAP_USD",
)


def _scrub_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _set_base_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """Populate every required field *except* DIPRES so each test controls it."""
    monkeypatch.setenv("XAI_API_KEY", "sk-x")
    monkeypatch.setenv("DEQUIENES_API_KEY", "dq-y")
    monkeypatch.setenv(
        "CHILECOMPRA_DSN", "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra"
    )
    monkeypatch.setenv("MINISTRIES_DSN", "postgresql://postgres:postgres@127.0.0.1:5439/ministries")


def test_dipres_dsn_accepts_direct_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Canonical `DIPRES_DSN` env var still populates `settings.dipres_dsn`."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)
    monkeypatch.setenv("DIPRES_DSN", "postgresql://user:pw@127.0.0.1:5440/dipres_real")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.dipres_dsn == "postgresql://user:pw@127.0.0.1:5440/dipres_real"


def test_dipres_dsn_accepts_dipres_db_url_alias(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """`DIPRES_DB_URL` (the dipres-mcp convention) feeds the same field."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)
    monkeypatch.setenv("DIPRES_DB_URL", "postgresql://mcp:mcp@127.0.0.1:5440/dipres_mcp")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.dipres_dsn == "postgresql://mcp:mcp@127.0.0.1:5440/dipres_mcp"


def test_dipres_dsn_prefers_dipres_dsn_over_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """When both are present, the canonical `DIPRES_DSN` wins over the alias."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)
    monkeypatch.setenv("DIPRES_DSN", "postgresql://canonical:pw@127.0.0.1:5440/canonical")
    monkeypatch.setenv("DIPRES_DB_URL", "postgresql://alias:pw@127.0.0.1:5440/alias")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.dipres_dsn == "postgresql://canonical:pw@127.0.0.1:5440/canonical"


def test_dipres_dsn_missing_both_raises(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Neither set → pydantic still rejects (field stays required)."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Empty-string DIPRES_DSN must NOT silently win over the alias.
#
# Pydantic's ``AliasChoices`` resolves the FIRST alias that is PRESENT,
# and an empty env var counts as present. Pre-fix the systemd layering
#
#     DIPRES_DSN=""
#     DIPRES_DB_URL=postgresql://...
#
# previously produced an empty ``dipres_dsn`` because the canonical alias
# "won" the resolution race. The validator rejects empty-string up front
# with an actionable message.
# ---------------------------------------------------------------------------


def test_dipres_dsn_rejects_empty_string_from_single_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Empty ``DIPRES_DSN`` alone must raise — no silent empty-pool surprise."""
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)
    monkeypatch.setenv("DIPRES_DSN", "")

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)  # type: ignore[call-arg]
    # Actionable message — ops reader must know to go set the alias.
    assert "DIPRES_DB_URL" in str(exc_info.value)


def test_dipres_dsn_empty_string_still_yields_to_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Empty canonical + populated alias → alias wins, not a ValidationError.

    Simulates layered environment configuration where ``DIPRES_DSN=`` is an
    empty placeholder and ``DIPRES_DB_URL=...`` supplies the real URL. The
    expected outcome is the alias URL populating ``settings.dipres_dsn`` —
    NOT the empty string.
    """
    _scrub_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _set_base_required(monkeypatch)
    monkeypatch.setenv("DIPRES_DSN", "")
    monkeypatch.setenv("DIPRES_DB_URL", "postgresql://mcp:mcp@127.0.0.1:5440/dipres_mcp")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.dipres_dsn == "postgresql://mcp:mcp@127.0.0.1:5440/dipres_mcp"
