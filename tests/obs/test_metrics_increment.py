"""Metric increment smoke tests — the hooks wired into pool /
runner / cache / dequienes / token bucket / queue must actually increment
their counters when the underlying event fires.

These tests do not start the HTTP server — they read the in-process
`CollectorRegistry` directly via the helpers the `obs.metrics` module
exports.
"""

from __future__ import annotations

from decimal import Decimal

from audit_agents.obs import metrics as obs_metrics


def _counter_value(name: str, labels: dict[str, str] | None = None) -> float:
    """Read a named counter's current value from the default registry."""
    return obs_metrics.get_metric_value(name, labels)


def test_observe_stage_duration_records_histogram() -> None:
    before = _counter_value("audit_agents_stage_duration_seconds_count", labels={"stage": "orders"})
    obs_metrics.observe_stage_duration("orders", 0.123)
    after = _counter_value("audit_agents_stage_duration_seconds_count", labels={"stage": "orders"})
    assert after == before + 1


def test_observe_pipeline_duration_records_histogram() -> None:
    before = _counter_value("audit_agents_pipeline_duration_seconds_count")
    obs_metrics.observe_pipeline_duration(5.5)
    after = _counter_value("audit_agents_pipeline_duration_seconds_count")
    assert after == before + 1


def test_increment_cache_hit_and_miss() -> None:
    before_hit = _counter_value("audit_agents_llm_cache_hits_total", labels={"role": "summarizer"})
    before_miss = _counter_value(
        "audit_agents_llm_cache_misses_total", labels={"role": "summarizer"}
    )
    obs_metrics.increment_cache_hit("summarizer")
    obs_metrics.increment_cache_miss("summarizer")
    after_hit = _counter_value("audit_agents_llm_cache_hits_total", labels={"role": "summarizer"})
    after_miss = _counter_value(
        "audit_agents_llm_cache_misses_total", labels={"role": "summarizer"}
    )
    assert after_hit == before_hit + 1
    assert after_miss == before_miss + 1


def test_increment_job_counters() -> None:
    before_enqueued = _counter_value("audit_agents_jobs_enqueued_total")
    obs_metrics.increment_jobs_enqueued(3)
    after_enqueued = _counter_value("audit_agents_jobs_enqueued_total")
    assert after_enqueued == before_enqueued + 3

    before_completed = _counter_value(
        "audit_agents_jobs_completed_total", labels={"status": "done"}
    )
    obs_metrics.increment_job_completed("done")
    after_completed = _counter_value("audit_agents_jobs_completed_total", labels={"status": "done"})
    assert after_completed == before_completed + 1

    before_failed = _counter_value("audit_agents_jobs_failed_total")
    obs_metrics.increment_job_failed()
    after_failed = _counter_value("audit_agents_jobs_failed_total")
    assert after_failed == before_failed + 1


def test_increment_dequienes_counters() -> None:
    before_ok = _counter_value("audit_agents_dequienes_requests_total", labels={"status": "ok"})
    obs_metrics.increment_dequienes_request("ok")
    after_ok = _counter_value("audit_agents_dequienes_requests_total", labels={"status": "ok"})
    assert after_ok == before_ok + 1

    before_cb = _counter_value("audit_agents_dequienes_circuit_open_total")
    obs_metrics.increment_dequienes_circuit_open()
    after_cb = _counter_value("audit_agents_dequienes_circuit_open_total")
    assert after_cb == before_cb + 1


def test_observe_token_bucket_wait() -> None:
    before = _counter_value("audit_agents_token_bucket_wait_seconds_count")
    obs_metrics.observe_token_bucket_wait(0.5)
    after = _counter_value("audit_agents_token_bucket_wait_seconds_count")
    assert after == before + 1


def test_llm_token_and_dollar_counters() -> None:
    before_in = _counter_value("audit_agents_llm_tokens_input_total", labels={"role": "summarizer"})
    before_out = _counter_value(
        "audit_agents_llm_tokens_output_total", labels={"role": "summarizer"}
    )
    before_dollars = _counter_value("audit_agents_llm_dollars_total", labels={"role": "summarizer"})
    obs_metrics.increment_llm_tokens("summarizer", input_tokens=100, output_tokens=50)
    obs_metrics.increment_llm_dollars("summarizer", Decimal("0.0123"))
    after_in = _counter_value("audit_agents_llm_tokens_input_total", labels={"role": "summarizer"})
    after_out = _counter_value(
        "audit_agents_llm_tokens_output_total", labels={"role": "summarizer"}
    )
    after_dollars = _counter_value("audit_agents_llm_dollars_total", labels={"role": "summarizer"})
    assert after_in == before_in + 100
    assert after_out == before_out + 50
    assert abs(after_dollars - before_dollars - 0.0123) < 1e-9


def test_gauge_pool_workers_busy() -> None:
    obs_metrics.set_pool_workers_busy(4)
    assert _counter_value("audit_agents_pool_workers_busy") == 4
    obs_metrics.set_pool_workers_busy(0)
    assert _counter_value("audit_agents_pool_workers_busy") == 0


def test_gauge_daily_usd_spent() -> None:
    obs_metrics.set_daily_usd_spent(Decimal("12.50"))
    assert _counter_value("audit_agents_daily_usd_spent") == 12.5
