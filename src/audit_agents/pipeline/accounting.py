"""Cost accounting helpers for the pipeline driver.

Every `run_agent` call may expose a `dollars` attribute (set by the LLM
cache / LiteLLM usage pricing), a native `usage.total_cost` from
LiteLLM's `completion_cost()`, or — for models LiteLLM doesn't price
natively — a token-usage block we can priced ourselves via the
`pricing_overrides` section of `config/models.yaml`.

`stage_dollars(run_result)` resolves those three sources in order:

    1. `run_result.dollars`                  — mock convention (tests).
    2. `run_result.usage.total_cost`
       or `run_result.usage.response_cost`   — LiteLLM native cost.
    3. Computed from `pricing_overrides`     — read
                                                the per-Mtok rates from
                                                `config/models.yaml` and
                                                multiply token counts by
                                                them in Decimal.

Why bother with (3)? LiteLLM's pricing table has no entry for
`xai/grok-4.20-reasoning`, so `completion_cost()` returns
`None` and every real run attributed `$0.00` to spend — the daily cap
was advisory, not enforceable. With (3) in place, `daily_usd_spent`
tracks the real xAI invoice to within rounding (1e-6 USD quantize).

Pure stdlib + the existing config loader; no side effects beyond the
`lru_cache`d YAML read inside `load_models_config`. Decimal end-to-end —
no float arithmetic anywhere on the cost path.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from audit_agents.config import ModelPricing, load_models_config

# LiteLLM's routing prefix — the `.model` attribute of a RunResult may
# carry it (`litellm/xai/grok-...`) or not (`xai/grok-...`). The pricing
# table is keyed by the unprefixed form, matching the LiteLLM convention.
# `_extract_model_id` strips the prefix so callers
# don't have to care.
_LITELLM_ROUTING_PREFIX = "litellm/"

# Decimal quantum for the cost meter — 1e-6 USD. Matches the smallest
# meaningful increment at Grok's cheapest rate ($0.20/Mtok cache-read
# times 1 token = $0.0000002, still representable — but six places is
# plenty for the stages we actually bill).
_COST_QUANTUM = Decimal("0.000001")

_MTOK = Decimal("1000000")


def compute_cost_from_usage(
    model_id: str,
    usage: Any,
    *,
    pricing: ModelPricing | None = None,
) -> Decimal:
    """Compute dollars from a token-usage block using `pricing`.

    Pure function. Caller supplies the pricing explicitly so this helper
    can be unit-tested without touching `config/models.yaml`; the
    `stage_dollars` facade resolves pricing from the model id when the
    pipeline driver calls in.

    Cost = non-cached-input + cached-input + output, all in Decimal:

        non_cached = max(prompt - cached, 0) * input_per_mtok  / 1_000_000
        cached     = cached                 * cache_read       / 1_000_000
        output     = completion_tokens      * output_per_mtok  / 1_000_000

    Missing attributes / ``None`` values default to zero so the helper
    stays total — caller shouldn't need a try/except around it. Guards
    for `usage is None` and `pricing is None` return ``Decimal("0")``
    early (the two cases we hit when the model isn't priced and the
    RunResult has no usage block either).

    Parameters
    ----------
    model_id
        Present for logging / future per-model dispatch; the helper
        itself doesn't branch on it today. Kept in the signature so
        `stage_dollars` can pass the extracted id through without a
        second parameter shape.
    usage
        Duck-typed `RunResult.usage` — we read `prompt_tokens`,
        `completion_tokens`, and `prompt_tokens_details.cached_tokens`
        via `getattr`. Pydantic models, dataclasses, and bare objects
        all work.
    pricing
        The `ModelPricing` block for `model_id`. ``None`` → return 0.

    Returns
    -------
    Decimal
        USD cost quantized to 1e-6. Zero when inputs are missing.
    """
    if usage is None or pricing is None:
        return Decimal("0")

    prompt = _as_decimal(getattr(usage, "prompt_tokens", 0))
    completion = _as_decimal(getattr(usage, "completion_tokens", 0))
    details = getattr(usage, "prompt_tokens_details", None)
    cached = _as_decimal(getattr(details, "cached_tokens", 0) if details is not None else 0)

    # Clamp non-cached to zero — a bogus `cached > prompt` should NOT
    # produce a negative input cost. We err toward charging no cache
    # discount rather than paying the provider to take our traffic.
    non_cached = prompt - cached
    if non_cached < Decimal("0"):
        non_cached = Decimal("0")

    input_cost = (non_cached * pricing.input_per_mtok) / _MTOK
    output_cost = (completion * pricing.output_per_mtok) / _MTOK

    cache_cost = Decimal("0")
    if pricing.cache_read_per_mtok is not None:
        cache_cost = (cached * pricing.cache_read_per_mtok) / _MTOK

    return (input_cost + output_cost + cache_cost).quantize(_COST_QUANTUM)


def stage_dollars(run_result: Any) -> Decimal:
    """Extract per-stage dollar cost from a `RunResult`-like object.

    Resolution order (see module docstring for the why):
      1. `run_result.dollars`                 — mock convention.
      2. `run_result.usage.total_cost`
         or `run_result.usage.response_cost` — LiteLLM native.
      3. Computed from `pricing_overrides`.
      4. `Decimal("0")`                       — no identifiable cost.

    Backward-compat note: the Phase-6 cost-cap tests inject
    `.dollars=<float>` directly on the RunResult and rely on that path
    beating every other source. Keep (1) first forever.
    """
    # (1) Mock convention — tests attach a scalar `.dollars`.
    raw = getattr(run_result, "dollars", None)
    if raw is not None:
        return _to_decimal(raw)

    usage = getattr(run_result, "usage", None)

    # (2) LiteLLM native cost. Two attribute names are in the wild:
    # `total_cost` on newer LiteLLM builds, `response_cost` on some
    # older ones and certain provider adapters. Prefer `total_cost`,
    # fall back to `response_cost`.
    #
    # Treat ``0.0`` as "no native cost" rather than a real zero
    # billing. Some LiteLLM xAI variants emit ``total_cost=0.0`` even
    # when the request billed real dollars (the pricing table lacks
    # an entry, so ``completion_cost()`` returns 0 and it's stamped
    # on the usage block). If we trusted that zero, daily-cap meter
    # would under-count and caps would become advisory. Dropping
    # through to the computed path recovers the correct cost.
    if usage is not None:
        native = getattr(usage, "total_cost", None)
        if native is None:
            native = getattr(usage, "response_cost", None)
        if native is not None and _to_decimal(native) > Decimal("0"):
            return _to_decimal(native)

    # (3) Compute from the model's `pricing_overrides` entry. We need
    # BOTH a model id and a usage block; either missing → (4).
    model_id = _extract_model_id(run_result)
    if model_id is None or usage is None:
        return Decimal("0")

    pricing = _resolve_pricing_for_model(model_id)
    return compute_cost_from_usage(model_id, usage, pricing=pricing)


# ---------------------------------------------------------------------------
# Internal helpers.
# ---------------------------------------------------------------------------


def _extract_model_id(run_result: Any) -> str | None:
    """Return the unprefixed model id from a RunResult, or None.

    `RunResult.model` can be a bare string (`"xai/grok-4.20-reasoning"`)
    or a string with LiteLLM's routing prefix
    (`"litellm/xai/grok-4.20-reasoning"`). Strip the prefix so the
    pricing lookup matches the `pricing_overrides` keys in
    `config/models.yaml`.
    """
    model = getattr(run_result, "model", None)
    if model is None:
        return None
    if not isinstance(model, str):
        return None
    return model.removeprefix(_LITELLM_ROUTING_PREFIX)


def _resolve_pricing_for_model(model_id: str) -> ModelPricing | None:
    """Look up the pricing block for `model_id` in `config/models.yaml`.

    Scans the role→ModelConfig map returned by `load_models_config()`
    (cached) and returns the first matching `.pricing`. Returns ``None``
    if no role uses this model id — which, for the MVP, means the model
    isn't covered by `pricing_overrides`, so the cost meter should fall
    through to ``Decimal("0")`` rather than raise.

    Note: we scan the resolved configs rather than the raw
    `pricing_overrides` dict so `_apply_pricing_override`'s precedence
    rules (inline `pricing:` on a role beats a global override) remain
    the single source of truth.
    """
    try:
        configs = load_models_config()
    except FileNotFoundError:
        return None

    for cfg in configs.values():
        resolved_id = cfg.litellm_model_id.removeprefix(_LITELLM_ROUTING_PREFIX)
        if resolved_id == model_id and cfg.pricing is not None:
            return cfg.pricing
    return None


def _as_decimal(value: Any) -> Decimal:
    """Coerce an int / float / None / Decimal to Decimal, treating None as 0.

    Used for token counts where the SDK may return ``None`` when the
    provider didn't report a field.
    """
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _to_decimal(value: Any) -> Decimal:
    """Coerce a scalar cost (int / float / str / Decimal) to Decimal.

    Separate from `_as_decimal` so mypy can distinguish the two intents
    at call sites — `_as_decimal` tolerates None (token counts),
    `_to_decimal` does not (costs are expected to be non-None by the
    time this is called).
    """
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


__all__ = [
    "compute_cost_from_usage",
    "stage_dollars",
]
