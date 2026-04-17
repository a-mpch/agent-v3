"""Observability test fixtures.

These tests exercise three small, side-effectful modules:

  * `obs.tracing` — the openai-agents SDK's `set_tracing_disabled(...)`
    flag is process-global, so every test flips the env var, drops the
    module from `sys.modules`, and re-imports so the on-import
    `set_tracing_disabled(True)` call re-runs.
  * `obs.logs` — `structlog.configure(...)` is likewise process-global;
    each test that cares resets structlog before exercising the helper.
  * `obs.metrics` — the default Prometheus `CollectorRegistry` is global
    and additive. Tests that start a server pick a free ephemeral port
    via `socket.bind(0)` and tear the thread down at exit (best-effort —
    `prometheus_client.start_http_server` returns the server instance
    starting at 0.20, which we use to call `.shutdown()`).
"""

from __future__ import annotations

import socket
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _seed_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Seed the pydantic-settings required keys so `Settings()` validates."""
    monkeypatch.setenv("XAI_API_KEY", "test-xai-key")
    monkeypatch.setenv("DEQUIENES_API_KEY", "test-dq-key")
    monkeypatch.setenv(
        "CHILECOMPRA_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra_test",
    )
    monkeypatch.setenv(
        "MINISTRIES_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5439/ministries_test",
    )
    monkeypatch.setenv(
        "DIPRES_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5440/dipres_test",
    )
    yield


def pick_free_port() -> int:
    """Bind a kernel-assigned ephemeral port and return it.

    There is a race window between closing the socket and the caller
    binding the port; for single-threaded test processes it is negligible.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
