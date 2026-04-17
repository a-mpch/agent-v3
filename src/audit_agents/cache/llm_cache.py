"""Postgres-backed LLM response cache.

Key shape (double-hashed, deterministic):

    key = sha256(model_id + ":" + prompt_version + ":" + sha256(input_canonical))

`input_canonical` is `json.dumps(inputs, sort_keys=True, separators=(",", ":"))` —
the same canonicalisation we use for `provider_jobs.payload`, so an input
reconstructed from the job payload reproduces the cache key deterministically.
The outer hash folds `model_id + prompt_version + input_hash` into one 64-char
string; the `llm_cache` PK is TEXT so collisions across unrelated roles are
impossible within the 256-bit hash space.

Prompt-bump invalidation: because `prompt_version` appears in the key, a
bump from `v3` → `v4` silently invalidates the bumped role's entries without
touching sibling roles' caches. The nightly TTL sweep (30 days) eventually
reclaims the stale rows.

`wrap_runner` is the integration seam — callers hand it their
`Runner.run`-compatible callable and a `role_for_agent(agent) -> str` lookup.
The wrapper extracts `model_id` from `agent.model` (or
`agent.model.model` for LitellmModel-like shapes), computes the key, and
either short-circuits on a cache hit or delegates to the inner runner and
stores the result on miss.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Protocol

import asyncpg

# ---------------------------------------------------------------------------
# Key construction.
# ---------------------------------------------------------------------------


def canonicalise(value: Any) -> str:
    """JSON-canonicalise an arbitrary value (sorted keys, compact separators)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _input_hash(input_canonical: str) -> str:
    return hashlib.sha256(input_canonical.encode("utf-8")).hexdigest()


def make_key(*, model_id: str, prompt_version: str, input_canonical: str) -> str:
    """Compute the llm_cache key.

    `input_canonical` is already the canonical JSON string (or any stable
    prompt-equivalent payload). The inner hash compresses arbitrarily long
    inputs; the outer hash folds model + prompt_version + input_hash.
    """
    inner = _input_hash(input_canonical)
    outer = hashlib.sha256(f"{model_id}:{prompt_version}:{inner}".encode()).hexdigest()
    return outer


# ---------------------------------------------------------------------------
# DB helpers.
# ---------------------------------------------------------------------------


_SELECT_SQL = "SELECT output_json FROM llm_cache WHERE key = $1;"

_INSERT_SQL = """
INSERT INTO llm_cache (
    key, model_id, role, prompt_version, input_hash,
    output_json, usage_json, dollars
)
VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8)
ON CONFLICT (key) DO NOTHING;
"""


async def get(pool: asyncpg.Pool, key: str) -> dict[str, Any] | None:
    """Return `output_json` for a hit, else None."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_SELECT_SQL, key)
    if row is None:
        return None
    raw: Any = row["output_json"]
    if isinstance(raw, str | bytes):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        # The table only ever stores dict payloads from wrap_runner;
        # a non-dict means we loaded a legacy or test-poisoned row.
        return None
    return raw


async def set(
    pool: asyncpg.Pool,
    key: str,
    *,
    model_id: str,
    role: str,
    prompt_version: str,
    input_hash: str,
    output: dict[str, Any],
    usage: dict[str, Any] | None,
    dollars: Decimal,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            _INSERT_SQL,
            key,
            model_id,
            role,
            prompt_version,
            input_hash,
            json.dumps(output),
            json.dumps(usage) if usage is not None else None,
            dollars,
        )


# ---------------------------------------------------------------------------
# Runner wrapper — the primary integration surface.
# ---------------------------------------------------------------------------


class _RunAgent(Protocol):
    async def __call__(self, agent: Any, prompt: str, **kwargs: Any) -> Any:  # pragma: no cover
        ...


def _resolve_model_id(agent: Any) -> str:
    """Coerce `agent.model` (a string, a LitellmModel, or a stub) to a string."""
    model = getattr(agent, "model", None)
    if model is None:
        return "unknown"
    inner = getattr(model, "model", None)
    if isinstance(inner, str):
        return inner
    if isinstance(model, str):
        return model
    return str(model)


def _output_to_dict(final_output: Any) -> dict[str, Any]:
    """Serialise a stage output to a JSON-safe dict for storage."""
    dump = getattr(final_output, "model_dump", None)
    if callable(dump):
        result = dump(mode="json")
        if isinstance(result, dict):
            return result
    if isinstance(final_output, dict):
        return final_output
    # Fallback — round-trip through json so test dicts with datetimes etc.
    # normalise to JSON-safe strings. We wrap the result so the declared
    # return type stays `dict[str, Any]` under mypy --strict.
    parsed = json.loads(json.dumps(final_output, default=str))
    if isinstance(parsed, dict):
        return parsed
    return {"value": parsed}


class _CachedRunResult:
    """Minimal stand-in for `Runner.run`'s RunResult on a cache hit.

    Carries the rehydrated `final_output` (a Pydantic model when the agent
    declared an `output_type`, else the raw stored dict) and a zero-dollar
    cost (cached responses are free). Callers that reach for `usage` get a
    placeholder `_ZeroUsage` with `total_cost=Decimal(0)`.

    Rehydrating to the declared `output_type` on HIT is load-bearing:
    downstream stage functions (e.g. `_stage_summarizer` in
    `pipeline.runner`) call Pydantic APIs such as `model_copy(update=...)`
    on `result.final_output`. A cache MISS naturally returns the Pydantic
    instance produced by the inner runner; a HIT that returned the raw
    dict would crash those callers.
    """

    __slots__ = ("dollars", "final_output", "usage")

    def __init__(self, final_output: Any) -> None:
        self.final_output = final_output
        self.dollars: Decimal = Decimal("0")

        class _ZeroUsage:
            total_cost = Decimal("0")

        self.usage = _ZeroUsage()


def wrap_runner(
    run_agent: _RunAgent,
    *,
    role_for_agent: Callable[[Any], str],
    prompt_version_for_role: dict[str, str],
    pool: asyncpg.Pool,
    enabled: bool = True,
) -> _RunAgent:
    """Wrap a `Runner.run`-compatible callable with a Postgres-backed cache.

    `role_for_agent` maps the agent instance to a role string (e.g.
    `"contrarian"`, `"summarizer"`). `prompt_version_for_role` supplies
    the current prompt version per role — bumping the value here is what
    triggers invalidation.

    `enabled=False` short-circuits the wrapper to the underlying runner
    (no reads, no writes) — useful for determinism tests that need to
    observe raw Runner output without caching interference.
    """

    async def _wrapped(agent: Any, prompt: str, **kwargs: Any) -> Any:
        if not enabled:
            return await run_agent(agent, prompt, **kwargs)

        role = role_for_agent(agent)
        prompt_version = prompt_version_for_role.get(role, "v0")
        model_id = _resolve_model_id(agent)
        input_canonical = canonicalise({"prompt": prompt, "role": role, **kwargs})
        inner_hash = _input_hash(input_canonical)
        key = make_key(
            model_id=model_id,
            prompt_version=prompt_version,
            input_canonical=input_canonical,
        )

        cached = await get(pool, key)
        if cached is not None:
            # Metric for cache hit (labelled by role).
            try:
                from audit_agents.obs import metrics as _obs_metrics

                _obs_metrics.increment_cache_hit(role)
            except Exception:  # pragma: no cover - defensive only
                pass
            # Rehydrate to the agent's declared `output_type` so HIT and
            # MISS both yield the same shape. Downstream stages call
            # Pydantic APIs (`model_copy(update=...)`, attribute access)
            # on `final_output`; returning the raw dict would crash them.
            # Agents without a typed output (tests, ad-hoc stubs) fall
            # through to the raw dict.
            output_type = getattr(agent, "output_type", None)
            validator = getattr(output_type, "model_validate", None)
            final_output: Any = validator(cached) if callable(validator) else cached
            return _CachedRunResult(final_output)

        # Metric for cache miss (labelled by role).
        try:
            from audit_agents.obs import metrics as _obs_metrics

            _obs_metrics.increment_cache_miss(role)
        except Exception:  # pragma: no cover - defensive only
            pass

        result = await run_agent(agent, prompt, **kwargs)
        output_dict = _output_to_dict(getattr(result, "final_output", result))
        dollars_raw = getattr(result, "dollars", None)
        if dollars_raw is None:
            usage = getattr(result, "usage", None)
            dollars_raw = getattr(usage, "total_cost", Decimal("0")) if usage else Decimal("0")
        dollars = dollars_raw if isinstance(dollars_raw, Decimal) else Decimal(str(dollars_raw))
        usage_obj = getattr(result, "usage", None)
        usage_dict: dict[str, Any] | None
        if usage_obj is None:
            usage_dict = None
        elif isinstance(usage_obj, dict):
            usage_dict = usage_obj
        else:
            # Best-effort extraction of common usage fields.
            usage_dict = {
                k: getattr(usage_obj, k)
                for k in ("total_cost", "input_tokens", "output_tokens")
                if hasattr(usage_obj, k)
            }
            if not usage_dict:
                usage_dict = None

        await set(
            pool,
            key,
            model_id=model_id,
            role=role,
            prompt_version=prompt_version,
            input_hash=inner_hash,
            output=output_dict,
            usage=usage_dict,
            dollars=dollars,
        )
        return result

    return _wrapped


__all__ = [
    "canonicalise",
    "get",
    "make_key",
    "set",
    "wrap_runner",
]
