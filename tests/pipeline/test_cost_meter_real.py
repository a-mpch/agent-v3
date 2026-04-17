"""Real-data cost meter via `pricing_overrides`.

`stage_dollars(run_result)` historically read `.dollars` (mock convention)
then `.usage.total_cost` (LiteLLM convention). Real LiteLLM
`RunResult.usage` for `xai/grok-4.20-reasoning` returns `None` for
`total_cost` because the model isn't in LiteLLM's pricing table
(pricing notes). Net effect: `daily_usd_spent=0` in all real runs;
caps were advisory.

`config/models.yaml` has a `pricing_overrides` block with per-Mtok rates
for `xai/grok-4.20-reasoning` ($2.00 input, $6.00 output, $0.20
cache_read). These tests pin the new `compute_cost_from_usage` helper
and the extended `stage_dollars` fall-through to compute cost ourselves
when LiteLLM returns None.

Decimal arithmetic end-to-end — no float drift anywhere in the cost
path. Tests follow the accounting invariant (accounting is a pure function
over `usage`).
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from audit_agents.config import ModelPricing, load_models_config
from audit_agents.pipeline.accounting import (
    compute_cost_from_usage,
    stage_dollars,
)

# ---------------------------------------------------------------------------
# Minimal usage stub — matches LiteLLM's attribute shape. We deliberately use
# a plain class (not Pydantic) so the getattr fall-throughs in the meter are
# exercised against the same duck-typed surface the real SDK presents.
# ---------------------------------------------------------------------------


class _UsageStub:
    """Duck-typed stand-in for `RunResult.usage`."""

    def __init__(
        self,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int | None = None,
        total_cost: Any = None,
        response_cost: Any = None,
    ) -> None:
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_cost = total_cost
        self.response_cost = response_cost
        if cached_tokens is not None:
            self.prompt_tokens_details = _PromptTokensDetails(cached_tokens)


class _PromptTokensDetails:
    def __init__(self, cached_tokens: int) -> None:
        self.cached_tokens = cached_tokens


class _RunResultStub:
    """Duck-typed stand-in for `RunResult` consumed by `stage_dollars`."""

    def __init__(
        self,
        *,
        dollars: Any = None,
        usage: _UsageStub | None = None,
        model: str | None = None,
        final_output: Any = None,
    ) -> None:
        if dollars is not None:
            self.dollars = dollars
        if usage is not None:
            self.usage = usage
        if model is not None:
            self.model = model
        self.final_output = final_output


# ---------------------------------------------------------------------------
# compute_cost_from_usage — pure arithmetic over a pricing block.
# ---------------------------------------------------------------------------


def test_compute_cost_from_usage_basic() -> None:
    """Input-only + output pricing — no cache column, no cached tokens.

    `1000 prompt * $2/Mtok + 500 completion * $6/Mtok`
      = 0.002 + 0.003
      = 0.005 USD (exactly, in Decimal).
    """
    pricing = ModelPricing(
        input_per_mtok=Decimal("2.00"),
        output_per_mtok=Decimal("6.00"),
    )
    usage = _UsageStub(prompt_tokens=1000, completion_tokens=500)

    cost = compute_cost_from_usage("xai/grok-4.20-reasoning", usage, pricing=pricing)

    assert cost == Decimal("0.005")


def test_compute_cost_with_cached_tokens() -> None:
    """Cached tokens are billed at `cache_read_per_mtok`, non-cached at input.

    prompt=10_000, cached=8_000, completion=1_000
      non-cached input = 2_000 * $2.00 / 1M  = 0.004
      cached           = 8_000 * $0.20 / 1M  = 0.0016
      output           = 1_000 * $6.00 / 1M  = 0.006
      total                                   = 0.0116 USD
    """
    pricing = ModelPricing(
        input_per_mtok=Decimal("2.00"),
        output_per_mtok=Decimal("6.00"),
        cache_read_per_mtok=Decimal("0.20"),
    )
    usage = _UsageStub(
        prompt_tokens=10_000,
        completion_tokens=1_000,
        cached_tokens=8_000,
    )

    cost = compute_cost_from_usage("xai/grok-4.20-reasoning", usage, pricing=pricing)

    assert cost == Decimal("0.011600")


def test_compute_cost_none_usage_returns_zero() -> None:
    """Defensive: missing usage never raises — just returns zero."""
    pricing = ModelPricing(
        input_per_mtok=Decimal("2.00"),
        output_per_mtok=Decimal("6.00"),
    )
    cost = compute_cost_from_usage("xai/grok-4.20-reasoning", None, pricing=pricing)
    assert cost == Decimal("0")


def test_compute_cost_none_pricing_returns_zero() -> None:
    """Defensive: missing pricing (unknown model) returns zero, not raise."""
    usage = _UsageStub(prompt_tokens=1000, completion_tokens=500)
    cost = compute_cost_from_usage("some/unknown-model", usage, pricing=None)
    assert cost == Decimal("0")


# ---------------------------------------------------------------------------
# stage_dollars — resolution order (mock .dollars → native → computed).
# ---------------------------------------------------------------------------


def test_stage_dollars_prefers_dollars_attr() -> None:
    """Mock convention wins: `.dollars` trumps any usage telemetry.

    Pipeline tests inject `.dollars` scalars directly on the RunResult;
    we MUST NOT break them by silently switching to computed values
    when a native total is also present.
    """
    run = _RunResultStub(
        dollars=0.42,
        usage=_UsageStub(
            prompt_tokens=1000,
            completion_tokens=500,
            total_cost=99.0,
        ),
        model="litellm/xai/grok-4.20-reasoning",
    )

    assert stage_dollars(run) == Decimal("0.42")


def test_stage_dollars_prefers_native_total_cost() -> None:
    """When LiteLLM reports a cost, we trust it — no local recomputation."""
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=100,
            completion_tokens=50,
            total_cost=0.77,
        ),
        model="litellm/xai/grok-4.20-reasoning",
    )

    assert stage_dollars(run) == Decimal("0.77")


def test_stage_dollars_prefers_response_cost_when_total_cost_missing() -> None:
    """Some LiteLLM builds expose `response_cost` instead of `total_cost`."""
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=100,
            completion_tokens=50,
            total_cost=None,
            response_cost=0.33,
        ),
        model="litellm/xai/grok-4.20-reasoning",
    )

    assert stage_dollars(run) == Decimal("0.33")


def test_stage_dollars_falls_through_on_zero_native_cost() -> None:
    """``total_cost=0.0`` must NOT short-circuit the meter.

    Some LiteLLM builds (notably certain xAI variants) emit
    ``total_cost=0.0`` even when the request billed real dollars. Pre-
    fix ``stage_dollars`` trusted a non-``None`` native total and
    skipped the ``pricing_overrides`` fall-through, so real Grok runs
    attributed $0.00 to the daily-cap meter and caps became advisory.

    Post-fix: zero native cost is treated as "no native cost" — we
    drop through to the computed path that uses ``pricing_overrides``.
    """
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=5000,
            completion_tokens=1000,
            total_cost=0.0,  # the buggy LiteLLM shape
        ),
        model="litellm/xai/grok-4.20-reasoning",
    )

    # Same expected value as the ADR-001 fall-through test — proving
    # that the computed path ran rather than the bogus zero winning.
    assert stage_dollars(run) == Decimal("0.016000")


def test_stage_dollars_falls_through_on_zero_response_cost() -> None:
    """Mirror of the above for the ``response_cost`` alias."""
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=5000,
            completion_tokens=1000,
            total_cost=None,
            response_cost=0.0,
        ),
        model="litellm/xai/grok-4.20-reasoning",
    )
    assert stage_dollars(run) == Decimal("0.016000")


def test_stage_dollars_falls_back_to_computed_grok_cost() -> None:
    """No .dollars, no native cost → compute from `pricing_overrides`.

    Model id: `xai/grok-4.20-reasoning` (the canonical Grok alias).
    Usage: prompt=5000, completion=1000.
    Expected: (5000*2 + 1000*6) / 1_000_000 = 0.016 USD.
    """
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=5000,
            completion_tokens=1000,
            total_cost=None,
        ),
        model="litellm/xai/grok-4.20-reasoning",
    )

    assert stage_dollars(run) == Decimal("0.016000")


def test_stage_dollars_accepts_unprefixed_model_id() -> None:
    """Both `litellm/xai/...` and `xai/...` must resolve pricing overrides."""
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=5000,
            completion_tokens=1000,
            total_cost=None,
        ),
        model="xai/grok-4.20-reasoning",
    )

    assert stage_dollars(run) == Decimal("0.016000")


def test_stage_dollars_unknown_model_returns_zero() -> None:
    """Unknown model + no native cost → Decimal('0') (no KeyError).

    Unknown models aren't priced — we DON'T want the pipeline to crash
    just because a run reported tokens against a model that isn't in
    `pricing_overrides`. Returning zero keeps caps advisory for that
    run; the daily-cap ratchet still functions for known models.
    """
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=5000,
            completion_tokens=1000,
            total_cost=None,
        ),
        model="some/unknown-model",
    )

    assert stage_dollars(run) == Decimal("0")


def test_stage_dollars_no_usage_no_dollars_returns_zero() -> None:
    """Backward compat with the previous behaviour for bare RunResults."""
    run = _RunResultStub()
    assert stage_dollars(run) == Decimal("0")


def test_stage_dollars_no_model_returns_zero() -> None:
    """If we can't identify the model, we can't compute — return zero."""
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=5000,
            completion_tokens=1000,
            total_cost=None,
        ),
        # no model attribute
    )
    assert stage_dollars(run) == Decimal("0")


# ---------------------------------------------------------------------------
# Integration-ish — pricing resolved from the real `config/models.yaml`.
# ---------------------------------------------------------------------------


def test_stage_dollars_resolves_pricing_from_models_yaml() -> None:
    """End-to-end: feed canonical model id, expect per-Mtok rates from YAML.

    Guards against silent drift: if anyone ever changes the yaml values
    and forgets to update the meter, this test catches it. We validate
    by computing the expected cost from the YAML-loaded pricing and
    asserting `stage_dollars` matches.
    """
    configs = load_models_config()
    # Every role uses the canonical Grok model; pricing is identical across
    # roles, so pick any.
    cfg = configs["council_contrarian"]
    assert cfg.pricing is not None
    yaml_pricing = cfg.pricing

    # Token counts designed to exercise all three price columns.
    prompt = 10_000
    completion = 2_000
    cached = 4_000

    expected = compute_cost_from_usage(
        "xai/grok-4.20-reasoning",
        _UsageStub(
            prompt_tokens=prompt,
            completion_tokens=completion,
            cached_tokens=cached,
        ),
        pricing=yaml_pricing,
    )

    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=prompt,
            completion_tokens=completion,
            cached_tokens=cached,
            total_cost=None,
        ),
        model="litellm/xai/grok-4.20-reasoning",
    )

    assert stage_dollars(run) == expected
    # Sanity: value is non-zero and makes arithmetic sense.
    assert expected > Decimal("0")


def test_stage_dollars_yaml_values_match_adr_001() -> None:
    """Pin the YAML pricing so the computed numbers match pricing notes."""
    configs = load_models_config()
    cfg = configs["summarizer"]
    assert cfg.pricing is not None
    assert cfg.pricing.input_per_mtok == Decimal("2.00")
    assert cfg.pricing.output_per_mtok == Decimal("6.00")
    assert cfg.pricing.cache_read_per_mtok == Decimal("0.20")


def test_stage_dollars_quantizes_to_six_decimal_places() -> None:
    """Cost values quantize to 1e-6 USD — no float drift, no long tails."""
    pricing = ModelPricing(
        input_per_mtok=Decimal("2.00"),
        output_per_mtok=Decimal("6.00"),
    )
    # 1 prompt token * 2 / 1M = 0.000002 — exactly representable at 1e-6.
    usage = _UsageStub(prompt_tokens=1, completion_tokens=0)

    cost = compute_cost_from_usage("xai/grok-4.20-reasoning", usage, pricing=pricing)

    # Decimal equality: the value AND its exponent both matter after quantize.
    assert cost == Decimal("0.000002")
    # Exponent pinned by the quantize(Decimal("0.000001")) call in the helper.
    assert cost.as_tuple().exponent == -6


def test_compute_cost_handles_missing_prompt_tokens_details() -> None:
    """`prompt_tokens_details` absent (older SDK shape) → zero cached tokens."""
    pricing = ModelPricing(
        input_per_mtok=Decimal("2.00"),
        output_per_mtok=Decimal("6.00"),
        cache_read_per_mtok=Decimal("0.20"),
    )
    # Explicitly omit cached_tokens from the stub.
    usage = _UsageStub(prompt_tokens=1000, completion_tokens=500)
    assert not hasattr(usage, "prompt_tokens_details")

    cost = compute_cost_from_usage("xai/grok-4.20-reasoning", usage, pricing=pricing)

    # Same as the basic test: no cache column applies.
    assert cost == Decimal("0.005")


@pytest.fixture
def _fake_models_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Write a minimal YAML + point the loader at it.

    Exercises the `_resolve_pricing_for_model` fall-through path without
    relying on the real project YAML — so we'd catch a regression where
    the helper hard-codes values instead of reading the file.
    """
    fake = tmp_path / "models.yaml"
    fake.write_text(
        """
pricing_overrides:
  "xai/grok-4.20-reasoning":
    input_per_mtok: 9.99
    output_per_mtok: 11.11
    cache_read_per_mtok: 0.50

roles:
  order_analyzer:
    litellm_model_id: "litellm/xai/grok-4.20-reasoning"
    temperature: 0.0
    max_output_tokens: 4096
    prompt_version: "v1"
  ubo_researcher:
    litellm_model_id: "litellm/xai/grok-4.20-reasoning"
    temperature: 0.0
    max_output_tokens: 4096
    prompt_version: "v1"
  dipres_xref:
    litellm_model_id: "litellm/xai/grok-4.20-reasoning"
    temperature: 0.0
    max_output_tokens: 4096
    prompt_version: "v1"
  council_contrarian:
    litellm_model_id: "litellm/xai/grok-4.20-reasoning"
    temperature: 0.0
    max_output_tokens: 4096
    prompt_version: "v1"
  council_multiperspective:
    litellm_model_id: "litellm/xai/grok-4.20-reasoning"
    temperature: 0.0
    max_output_tokens: 4096
    prompt_version: "v1"
  council_strategic:
    litellm_model_id: "litellm/xai/grok-4.20-reasoning"
    temperature: 0.0
    max_output_tokens: 4096
    prompt_version: "v1"
  summarizer:
    litellm_model_id: "litellm/xai/grok-4.20-reasoning"
    temperature: 0.0
    max_output_tokens: 4096
    prompt_version: "v1"
""",
        encoding="utf-8",
    )
    # Clear the lru_cache + redirect the default path.
    load_models_config.cache_clear()
    monkeypatch.setattr(
        "audit_agents.config._default_models_yaml_path",
        lambda: fake,
    )
    yield fake
    load_models_config.cache_clear()


def test_stage_dollars_uses_loader_for_pricing_resolution(
    _fake_models_yaml: Path,
) -> None:
    """`stage_dollars` must consult the YAML loader — not hard-code values.

    We swap the YAML with absurd rates ($9.99 input, $11.11 output) and
    assert those rates surface in the computed cost. If the meter were
    hard-coded to the ADR-001 values, this test would fail.
    """
    run = _RunResultStub(
        usage=_UsageStub(
            prompt_tokens=1000,
            completion_tokens=1000,
            total_cost=None,
        ),
        model="litellm/xai/grok-4.20-reasoning",
    )

    # 1000 * 9.99 / 1M + 1000 * 11.11 / 1M
    #   = 0.00999 + 0.01111
    #   = 0.02110
    assert stage_dollars(run) == Decimal("0.021100")
