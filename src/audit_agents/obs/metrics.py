"""Prometheus metrics.

Populates a set of counters/histograms/gauges at import time, so scraping
the exposition endpoint returns all of them even when their values are
zero. Exposition is on **loopback only**: the `start_metrics_server`
helper refuses any non-loopback bind address with a clear `ValueError`.

The metric name list here IS the contract — `tests/obs/test_metrics.py`
pins it. Adding a metric means updating both the registry here and the
asserted name list in the test.

Why a small helper API rather than exposing the Counter objects directly?
Two reasons:

  1. The integration hooks (pool, runner, cache, dequienes, token bucket,
     queue) need to fire these by name without every call site importing
     the specific Counter. A helper like `increment_cache_hit(role)`
     keeps the call sites short and the registry private.
  2. Tests assert the exact metric names via the Prometheus text-format
     exposition; having our metrics go through `CollectorRegistry` (the
     default) means `httpx.get('/metrics')` reflects them uniformly.

Thread safety — `prometheus_client` Counters/Histograms/Gauges are
documented thread-safe and safe under asyncio because GIL-atomic
`_value.set`/`_value.inc` backs each mutation.
"""

from __future__ import annotations

import threading
from decimal import Decimal

from prometheus_client import REGISTRY as _DEFAULT_REGISTRY
from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    start_http_server,
)

# ---------------------------------------------------------------------------
# Registry — use the default registry so `start_http_server` defaults work.
# ---------------------------------------------------------------------------

REGISTRY: CollectorRegistry = _DEFAULT_REGISTRY

# ---------------------------------------------------------------------------
# Metric objects.
# ---------------------------------------------------------------------------

# Jobs / queue
_jobs_enqueued = Counter(
    "audit_agents_jobs_enqueued_total",
    "Number of provider_jobs rows newly inserted into the queue.",
)
_jobs_completed = Counter(
    "audit_agents_jobs_completed_total",
    "Terminal job completions (done / cost_exceeded).",
    labelnames=("status",),
)
_jobs_failed = Counter(
    "audit_agents_jobs_failed_total",
    "Jobs that crashed past the retry budget (terminal 'failed' status).",
)

# Pipeline
_stage_duration = Histogram(
    "audit_agents_stage_duration_seconds",
    "Wall-clock duration per pipeline stage.",
    labelnames=("stage",),
    buckets=(0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0),
)
_pipeline_duration = Histogram(
    "audit_agents_pipeline_duration_seconds",
    "Wall-clock duration of an end-to-end provider pipeline.",
    buckets=(1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0, 1800.0),
)

# LLM usage + cost
_llm_tokens_input = Counter(
    "audit_agents_llm_tokens_input_total",
    "Input tokens consumed by LLM calls, per role.",
    labelnames=("role",),
)
_llm_tokens_output = Counter(
    "audit_agents_llm_tokens_output_total",
    "Output tokens produced by LLM calls, per role.",
    labelnames=("role",),
)
_llm_dollars = Counter(
    "audit_agents_llm_dollars_total",
    "Dollar spend on LLM calls, per role.",
    labelnames=("role",),
)

# Cache (postgres llm_cache)
_llm_cache_hits = Counter(
    "audit_agents_llm_cache_hits_total",
    "LLM response cache hits, per role.",
    labelnames=("role",),
)
_llm_cache_misses = Counter(
    "audit_agents_llm_cache_misses_total",
    "LLM response cache misses, per role.",
    labelnames=("role",),
)

# DeQuienes connector
_dequienes_requests = Counter(
    "audit_agents_dequienes_requests_total",
    "DeQuienes HTTP attempts, labelled by outcome.",
    labelnames=("status",),  # ok | 429 | 5xx | other
)
_dequienes_circuit_open = Counter(
    "audit_agents_dequienes_circuit_open_total",
    "Number of times the DeQuienes circuit breaker opened.",
)

# Token bucket
_token_bucket_wait = Histogram(
    "audit_agents_token_bucket_wait_seconds",
    "Time a caller waited inside TokenBucket.acquire().",
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0),
)

# Upstream connector query latency.
#
# Each upstream Postgres (chilecompra / ministries / dipres) has a
# different expected envelope — chilecompra is a 37M-row table where
# p95 < 200ms relies on the correct indexes; ministries is ~276K rows
# with p95 < 50ms; dipres is Azure-managed over a tunnel and p95 sits
# 100-300ms. The bucket list below straddles all three envelopes so
# the same histogram answers "is my upstream healthy" for each.
#
# Cardinality bound: `source` is a closed enum of three strings, and
# `method` is the fixed enum of connector *_real method names. We do
# NOT accept user-controlled input into either label — the
# `observe_upstream_query_duration` helper is the only path, and its
# call sites are module-level constants.
_upstream_query_duration = Histogram(
    "audit_agents_upstream_query_duration_seconds",
    "Wall-clock duration of a single upstream connector SQL query.",
    labelnames=("source", "method"),
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0),
)

# Safety envelope
#
# Fires each time the summarizer narrative is REPLACED with the
# refused-output template (council did not land a confident verdict).
# A rising rate is an operator-facing signal — model outages, tool
# outages, or a change that made evidence thresholds too strict.
# No labels: the counter is a single-bucket reliability metric.
_safety_envelope_refused = Counter(
    "audit_agents_safety_refused_total",
    "Summarizer narratives replaced with the refused-output template.",
)

# Narrative-fidelity fallback
#
# Fires each time the summarizer narrative is REPLACED with the
# deterministic structured fallback because the fidelity retry failed
# to ground the prose in upstream facts. A rising rate is an
# operator-facing signal — prompt drift, model regression, or a new
# upstream-schema shape we didn't anticipate.
_narrative_fallback = Counter(
    "audit_agents_narrative_fallback_total",
    "Summarizer narratives replaced with the structured fallback after fidelity retry failed.",
)

# Pool / meter
_pool_workers_busy = Gauge(
    "audit_agents_pool_workers_busy",
    "Worker coroutines currently running a pipeline.",
)
_daily_usd_spent = Gauge(
    "audit_agents_daily_usd_spent",
    "Current day's LLM dollar spend (mirrors harness_meters).",
)


# ---------------------------------------------------------------------------
# Public API — small helpers the integration hooks call.
# ---------------------------------------------------------------------------


def increment_jobs_enqueued(n: int = 1) -> None:
    if n > 0:
        _jobs_enqueued.inc(n)


def increment_job_completed(status: str) -> None:
    _jobs_completed.labels(status=status).inc()


def increment_job_failed() -> None:
    _jobs_failed.inc()


def observe_stage_duration(stage: str, seconds: float) -> None:
    _stage_duration.labels(stage=stage).observe(seconds)


def observe_pipeline_duration(seconds: float) -> None:
    _pipeline_duration.observe(seconds)


def increment_llm_tokens(role: str, *, input_tokens: int, output_tokens: int) -> None:
    if input_tokens > 0:
        _llm_tokens_input.labels(role=role).inc(input_tokens)
    if output_tokens > 0:
        _llm_tokens_output.labels(role=role).inc(output_tokens)


def increment_llm_dollars(role: str, dollars: Decimal | float) -> None:
    amount = float(dollars) if not isinstance(dollars, float) else dollars
    if amount > 0:
        _llm_dollars.labels(role=role).inc(amount)


def increment_cache_hit(role: str) -> None:
    _llm_cache_hits.labels(role=role).inc()


def increment_cache_miss(role: str) -> None:
    _llm_cache_misses.labels(role=role).inc()


def increment_dequienes_request(status: str) -> None:
    _dequienes_requests.labels(status=status).inc()


def increment_dequienes_circuit_open() -> None:
    _dequienes_circuit_open.inc()


def observe_token_bucket_wait(seconds: float) -> None:
    _token_bucket_wait.observe(seconds)


def increment_safety_envelope_refused() -> None:
    """Record one refused-output replacement."""
    _safety_envelope_refused.inc()


def increment_narrative_fallback() -> None:
    """Record one narrative-fidelity fallback replacement."""
    _narrative_fallback.inc()


def observe_upstream_query_duration(
    source: str,
    method: str,
    seconds: float,
) -> None:
    """Record one upstream SQL query duration.

    ``source`` is the upstream name (``chilecompra`` / ``ministries``
    / ``dipres``). ``method`` is the connector method name (e.g.
    ``list_providers_real``). Both are expected to be constants at the
    call site — the helper intentionally does not sanitise them, so a
    typo in a label string surfaces as a prometheus scrape anomaly
    rather than silently succeeding.
    """
    _upstream_query_duration.labels(source=source, method=method).observe(seconds)


def set_pool_workers_busy(n: int) -> None:
    _pool_workers_busy.set(n)


def set_daily_usd_spent(dollars: Decimal | float) -> None:
    _daily_usd_spent.set(float(dollars))


# ---------------------------------------------------------------------------
# Test helper — read a metric back by name (no public scrape).
# ---------------------------------------------------------------------------


def get_metric_value(name: str, labels: dict[str, str] | None = None) -> float:
    """Return the current value of the named sample, or 0.0 if missing.

    `labels` (if supplied) is matched as an exact label-dict; metrics
    with no labels ignore it. Histograms expose `_count` / `_sum` /
    `_bucket` as distinct samples — pass the fully-suffixed name.
    """
    for metric in REGISTRY.collect():
        for sample in metric.samples:
            if sample.name != name:
                continue
            if labels is None:
                if not sample.labels:
                    return float(sample.value)
                # No label filter but labelled sample — only match if the
                # caller is looking for a single-cardinality metric (e.g. a
                # Gauge with no labels). Fall through; we return the first.
                return float(sample.value)
            if all(sample.labels.get(k) == v for k, v in labels.items()):
                # For histograms, require EXACT label match (including
                # `le` for buckets); the tests pass only the user-facing
                # labels, so we allow extra `le` label on buckets.
                extra = set(sample.labels) - set(labels)
                if extra - {"le"} == set():
                    return float(sample.value)
    return 0.0


# ---------------------------------------------------------------------------
# Exposition — loopback-only bind enforced.
# ---------------------------------------------------------------------------


_LOOPBACK_ADDRS = frozenset({"127.0.0.1", "::1", "localhost"})

_server_lock = threading.Lock()
_started_servers: dict[tuple[str, int], object] = {}


def start_metrics_server(addr: str = "127.0.0.1", port: int = 9100) -> None:
    """Start the Prometheus exposition HTTP server on loopback.

    The exposition endpoint binds `127.0.0.1:9100` by default; non-loopback
    addresses are rejected here — there is deliberately no flag to override.

    Repeated calls with the same `(addr, port)` tuple are no-ops; the
    pool supervisor and the CLI both call this eagerly so a second
    call should not throw a bind error.
    """
    if addr not in _LOOPBACK_ADDRS:
        raise ValueError(
            f"metrics exposition must bind loopback only ({sorted(_LOOPBACK_ADDRS)}), got {addr!r}"
        )

    key = (addr, port)
    with _server_lock:
        if key in _started_servers:
            return
        # `start_http_server` returns (server, thread) on recent
        # prometheus_client versions; older ones return None. We store
        # whatever comes back so callers that want to test .shutdown()
        # can access it, and we guard future calls from re-binding.
        server = start_http_server(port, addr=addr)
        _started_servers[key] = server


__all__ = [
    "get_metric_value",
    "increment_cache_hit",
    "increment_cache_miss",
    "increment_dequienes_circuit_open",
    "increment_dequienes_request",
    "increment_job_completed",
    "increment_job_failed",
    "increment_jobs_enqueued",
    "increment_llm_dollars",
    "increment_llm_tokens",
    "increment_narrative_fallback",
    "increment_safety_envelope_refused",
    "observe_pipeline_duration",
    "observe_stage_duration",
    "observe_token_bucket_wait",
    "observe_upstream_query_duration",
    "set_daily_usd_spent",
    "set_pool_workers_busy",
    "start_metrics_server",
]
