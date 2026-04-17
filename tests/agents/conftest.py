"""tests/agents/conftest.py — agent-factory test fixtures.

Phase-5 factories call `Settings()` via `_load_settings()` to obtain the
xAI API key. The production `.env` only ships the real xAI key (other
fields are populated per-developer); tests must not depend on developer-
local state. This conftest seeds every required env var with a synthetic
value so `Settings()` validates cleanly in CI.

The xAI key we set here is a sentinel ("test-xai-key") — no network
traffic happens during Agent construction (the `no_network` fixture in
`test_construction.py` proves that), so the sentinel never reaches xAI.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _seed_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensure `Settings()` can validate without touching a real `.env`."""
    monkeypatch.setenv("XAI_API_KEY", "test-xai-key")
    monkeypatch.setenv("DEQUIENES_API_KEY", "test-dq-key")
    monkeypatch.setenv(
        "CHILECOMPRA_DSN", "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra_test"
    )
    monkeypatch.setenv(
        "MINISTRIES_DSN", "postgresql://postgres:postgres@127.0.0.1:5439/ministries_test"
    )
    monkeypatch.setenv("DIPRES_DSN", "postgresql://postgres:postgres@127.0.0.1:5440/dipres_test")
    # Clear the `_load_settings` lru_cache so the freshly-seeded env wins
    # over anything an earlier test memoised.
    try:
        from audit_agents.agents import _load_settings

        _load_settings.cache_clear()
    except ImportError:
        # If the import fails, the cache does not exist yet.
        pass
    yield
    try:
        from audit_agents.agents import _load_settings

        _load_settings.cache_clear()
    except ImportError:
        pass
