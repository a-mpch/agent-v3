"""Prometheus metrics exposure tests.

Every required metric name MUST be exposed on the
`/metrics` endpoint on 127.0.0.1:<port>. We assert the exact name list
below so a rename, typo, or silent drop fails this test.
"""

from __future__ import annotations

import httpx

from audit_agents.obs import metrics as obs_metrics

from .conftest import pick_free_port

REQUIRED_METRIC_NAMES: tuple[str, ...] = (
    "audit_agents_jobs_enqueued_total",
    "audit_agents_jobs_completed_total",
    "audit_agents_jobs_failed_total",
    "audit_agents_stage_duration_seconds",
    "audit_agents_llm_tokens_input_total",
    "audit_agents_llm_tokens_output_total",
    "audit_agents_llm_dollars_total",
    "audit_agents_llm_cache_hits_total",
    "audit_agents_llm_cache_misses_total",
    "audit_agents_dequienes_requests_total",
    "audit_agents_dequienes_circuit_open_total",
    "audit_agents_token_bucket_wait_seconds",
    "audit_agents_pipeline_duration_seconds",
    "audit_agents_pool_workers_busy",
    "audit_agents_daily_usd_spent",
)


def test_start_metrics_server_exposes_all_spec_7_6_names() -> None:
    port = pick_free_port()
    obs_metrics.start_metrics_server(addr="127.0.0.1", port=port)

    resp = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=5.0)
    assert resp.status_code == 200, f"metrics scrape failed: {resp.status_code}"
    body = resp.text

    missing: list[str] = []
    for name in REQUIRED_METRIC_NAMES:
        # Counters have _total suffix emitted verbatim; histograms emit
        # _bucket / _sum / _count with the base name. Searching for the
        # base name (sans suffix checks) catches both.
        if name not in body:
            missing.append(name)

    assert not missing, f"missing metric names in /metrics body:\n  {missing}\n\nbody:\n{body}"


def test_start_metrics_server_binds_loopback_only() -> None:
    """Smoke: the bind address is 127.0.0.1, not 0.0.0.0."""
    port = pick_free_port()
    obs_metrics.start_metrics_server(addr="127.0.0.1", port=port)
    # If the server bound 0.0.0.0, a scrape via the explicit loopback
    # address still succeeds; the negative case lives in test_loopback_only.
    resp = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=5.0)
    assert resp.status_code == 200


def test_second_start_on_same_port_is_idempotent() -> None:
    """Calling `start_metrics_server` twice with the same addr must not crash.

    The pool supervisor may call `start_metrics_server` eagerly and tests
    likewise — we want a no-op on the second call rather than a bind
    failure.
    """
    port = pick_free_port()
    obs_metrics.start_metrics_server(addr="127.0.0.1", port=port)
    obs_metrics.start_metrics_server(addr="127.0.0.1", port=port)
    resp = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=5.0)
    assert resp.status_code == 200
