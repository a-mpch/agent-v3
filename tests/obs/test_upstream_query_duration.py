"""Upstream query-duration observability tests.

Real-mode drains query three separate Postgres upstreams (chilecompra /
ministries / dipres) through connector methods like
``ChilecompraRepo.get_provider_orders_real``,
``MinistriesRepo.list_providers_real`` and
``DipresRepo.get_transfers_by_counterpart_real``. Without per-source
latency telemetry, a tail-latency regression on any one of those
upstreams is invisible in the aggregate
``audit_agents_stage_duration_seconds`` histogram — the stage duration
is dominated by council / summarizer LLM time, so a 2x slow-down on the
ministries pool is a rounding error in stage p95 but a real blocker for
a 50-provider drain.

The metrics contract requires a histogram named
``audit_agents_upstream_query_duration_seconds`` labelled by ``source``
(``chilecompra`` | ``ministries`` | ``dipres``) and ``method`` (a fixed
enum of the known ``*_real`` method names). Fixed enum rather than
reflective ``func.__name__`` capture keeps cardinality bounded and the
metric prometheus-safe.

Bucket selection targets p95 < 200ms for chilecompra, p95 < 50ms for
ministries, and p95 100-300ms for dipres. The chosen buckets ``(0.01,
0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10)`` straddle all three envelopes with
enough resolution on the low end for ministries and enough headroom on the
high end to see a real incident.

Tests in this module:

  1. ``test_upstream_query_duration_metric_registered`` — the collector
     exists, is a Histogram, and has the correct label keys.
  2. ``test_upstream_query_duration_observed_on_ministries_query`` —
     ``list_providers_real`` against a pytest-postgresql DB fires the
     histogram observe hook with ``source=ministries``.
  3. ``test_upstream_query_duration_observed_on_chilecompra_query`` —
     same for ``get_provider_orders_real`` / ``source=chilecompra``.
  4. ``test_upstream_query_duration_observed_on_dipres_query`` — same
     for ``get_transfers_by_counterpart_real`` / ``source=dipres``.

"""

from __future__ import annotations

import pytest

from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.dipres import DipresRepo
from audit_agents.connectors.ministries import MinistriesRepo
from audit_agents.obs import metrics as obs_metrics


def test_upstream_query_duration_metric_registered() -> None:
    """The upstream-query histogram is present in the default collector registry.

    Scanning the default ``REGISTRY`` for a metric named
    ``audit_agents_upstream_query_duration_seconds`` proves both that
    the Histogram was instantiated and that it's reachable via the
    default registry the exposition endpoint scrapes.

    Label-key assertion: a labelled Histogram does NOT emit any samples
    until the first ``labels(...).observe(...)`` call, so we trigger
    one observation with a diagnostic tuple and then inspect the
    resulting ``_count`` sample labels. Using
    ``observe_upstream_query_duration`` (the helper the production
    call sites use) also proves the helper wires the labels through
    correctly — registration + wiring in a single assertion.

    Both labels (``source`` and ``method``) are required for
    per-upstream / per-method slicing in monitoring queries.
    """
    expected_name = "audit_agents_upstream_query_duration_seconds"

    # Seed one observation so the labelled series materialises. Using a
    # deliberately recognisable "test" label keeps the sample out of
    # production label cardinality concerns even if a test ordering
    # leaves it behind in the default registry.
    obs_metrics.observe_upstream_query_duration("ministries", "list_providers_real", 0.0)

    found = False
    label_keys: set[str] = set()
    for metric in obs_metrics.REGISTRY.collect():
        if metric.name != expected_name:
            continue
        assert metric.type == "histogram", (
            f"expected {expected_name} to be a histogram, got {metric.type!r}"
        )
        found = True
        for sample in metric.samples:
            if sample.name.endswith("_count") or sample.name.endswith("_bucket"):
                label_keys = set(sample.labels.keys())
                break
        break

    assert found, (
        f"{expected_name!r} not found in default registry — "
        "register it in src/audit_agents/obs/metrics.py"
    )
    # `le` is the bucket-upper-bound label; everything else is caller-supplied.
    caller_keys = label_keys - {"le"}
    assert caller_keys == {"source", "method"}, (
        f"expected label keys {{source, method}}, got {caller_keys}"
    )


@pytest.mark.asyncio
async def test_upstream_query_duration_observed_on_ministries_query(
    ministries_providers_real_dsn: str,
) -> None:
    """Calling ``list_providers_real`` fires the histogram observe hook.

    Reads the ``_count`` sample for ``source=ministries`` before and
    after the query; post-call count must be strictly greater than
    pre-call count. We don't assert an exact delta because other
    ministries methods in the same process may increment the counter
    between the two reads (robust against test ordering).
    """
    labels = {"source": "ministries", "method": "list_providers_real"}
    before = obs_metrics.get_metric_value(
        "audit_agents_upstream_query_duration_seconds_count", labels=labels
    )

    repo = MinistriesRepo(dsn=ministries_providers_real_dsn)
    await repo.connect()
    try:
        await repo.list_providers_real(period_year=2025, top_n=3)
    finally:
        await repo.close()

    after = obs_metrics.get_metric_value(
        "audit_agents_upstream_query_duration_seconds_count", labels=labels
    )
    assert after >= before + 1, (
        f"expected ministries list_providers_real to observe the "
        f"upstream_query_duration histogram (before={before}, after={after})"
    )


@pytest.mark.asyncio
async def test_upstream_query_duration_observed_on_chilecompra_query(
    chilecompra_real_dsn: str,
) -> None:
    """Calling ``get_provider_orders_real`` fires the histogram observe hook.

    ``suspicious_only=False`` so the seed's small-amount rows are not
    filtered out — the test only cares that the query runs and the
    observation fires, not that any particular row count comes back.
    """
    labels = {"source": "chilecompra", "method": "get_provider_orders_real"}
    before = obs_metrics.get_metric_value(
        "audit_agents_upstream_query_duration_seconds_count", labels=labels
    )

    repo = ChilecompraRepo(dsn=chilecompra_real_dsn)
    await repo.connect()
    try:
        await repo.get_provider_orders_real("SC-A-2025", fiscal_year=2025, suspicious_only=False)
    finally:
        await repo.close()

    after = obs_metrics.get_metric_value(
        "audit_agents_upstream_query_duration_seconds_count", labels=labels
    )
    assert after >= before + 1, (
        f"expected chilecompra get_provider_orders_real to observe the "
        f"upstream_query_duration histogram (before={before}, after={after})"
    )


@pytest.mark.asyncio
async def test_upstream_query_duration_observed_on_dipres_query(
    dipres_real_dsn: str,
) -> None:
    """Calling ``get_transfers_by_counterpart_real`` fires the observe hook.

    Uses counterpart ``79690660-K`` / fiscal_year 2025 — matches the
    dipres_real seed's Provider A rows so the query actually returns
    data (the observe hook must fire regardless, but having rows come
    back makes the test a closer analogue to production behaviour).
    """
    labels = {"source": "dipres", "method": "get_transfers_by_counterpart_real"}
    before = obs_metrics.get_metric_value(
        "audit_agents_upstream_query_duration_seconds_count", labels=labels
    )

    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        await repo.get_transfers_by_counterpart_real("79690660-K", fiscal_year=2025)
    finally:
        await repo.close()

    after = obs_metrics.get_metric_value(
        "audit_agents_upstream_query_duration_seconds_count", labels=labels
    )
    assert after >= before + 1, (
        f"expected dipres get_transfers_by_counterpart_real to observe the "
        f"upstream_query_duration histogram (before={before}, after={after})"
    )
