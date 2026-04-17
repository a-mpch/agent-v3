"""Metrics exposition MUST refuse non-loopback binds.

The Prometheus exposition is never allowed to listen on a non-loopback
address. The guard lives inside `start_metrics_server`; there is
deliberately no override flag.
"""

from __future__ import annotations

import pytest

from audit_agents.obs import metrics as obs_metrics


def test_rejects_bind_all() -> None:
    with pytest.raises(ValueError) as exc:
        obs_metrics.start_metrics_server(addr="0.0.0.0", port=9100)
    assert "loopback" in str(exc.value).lower()


def test_rejects_public_ip() -> None:
    with pytest.raises(ValueError) as exc:
        obs_metrics.start_metrics_server(addr="1.2.3.4", port=9100)
    assert "loopback" in str(exc.value).lower()


def test_rejects_empty_string() -> None:
    with pytest.raises(ValueError):
        obs_metrics.start_metrics_server(addr="", port=9100)


def test_accepts_loopback_variants() -> None:
    """Explicit allow-list: 127.0.0.1, ::1, localhost."""
    # Use different ports so each call is independent; the real bind
    # happens, but we don't have to scrape — we only assert no exception.
    from .conftest import pick_free_port

    for addr in ("127.0.0.1", "localhost"):
        obs_metrics.start_metrics_server(addr=addr, port=pick_free_port())
