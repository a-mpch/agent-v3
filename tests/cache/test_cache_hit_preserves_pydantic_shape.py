"""Regression test — cache HIT must return a Pydantic instance, not a raw dict.

Downstream stage functions (`pipeline.runner._stage_summarizer` etc.) call
Pydantic APIs such as `model_copy(update=...)` on `result.final_output`.
A cache MISS naturally yields the Pydantic model the agent's `output_type`
declared; a HIT that returned the raw JSONB-decoded dict would crash those
callers. This test pins the rehydration on the HIT path.

The bug surfaces whenever two different prompts canonicalise identically
(e.g. two providers yielding the same synthetic severity) — the second
call hits cache and previously crashed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal

import asyncpg
import pytest_asyncio
from pydantic import BaseModel

from audit_agents.cache import llm_cache

# ---------------------------------------------------------------------------
# Minimal Pydantic shape standing in for any real stage output_type.
# ---------------------------------------------------------------------------


class TinyOutput(BaseModel):
    severity: str
    confidence: float


# ---------------------------------------------------------------------------
# Fake agent stub — mirrors the attributes `wrap_runner` reads:
# `.name` (role), `.model` (id), `.output_type` (Pydantic class).
# ---------------------------------------------------------------------------


class _TinyAgent:
    def __init__(self) -> None:
        self.name = "tiny"
        self.model = "litellm/xai/grok-4.20-reasoning"
        self.output_type = TinyOutput


# ---------------------------------------------------------------------------
# Counting runner — produces a real Pydantic instance on MISS (matches
# Runner.run's contract: final_output is an instance of agent.output_type)
# and records call counts so we can prove the second call was a HIT.
# ---------------------------------------------------------------------------


class _CountingRunner:
    def __init__(self, output: TinyOutput) -> None:
        self._output = output
        self.calls = 0

    async def __call__(self, agent: object, prompt: str, **kwargs: object) -> object:
        self.calls += 1
        outer = self._output

        class _R:
            final_output = outer
            dollars = Decimal("0.01")

        return _R()


@pytest_asyncio.fixture
async def pool(app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(app_dsn)
    try:
        yield p
    finally:
        await p.close()


async def test_cache_hit_rehydrates_pydantic_output_type(
    pool: asyncpg.Pool,
) -> None:
    """MISS then HIT: both results' final_output must be TinyOutput instances."""
    runner = _CountingRunner(TinyOutput(severity="MEDIUM", confidence=0.42))
    wrapped = llm_cache.wrap_runner(
        runner,
        role_for_agent=lambda a: a.name,  # type: ignore[attr-defined]
        prompt_version_for_role={"tiny": "v1"},
        pool=pool,
    )
    agent = _TinyAgent()

    # First call — cache MISS, real Runner produces a Pydantic instance.
    r1 = await wrapped(agent, "prompt-A")
    assert isinstance(r1.final_output, TinyOutput), (
        "MISS must return Pydantic instance (runner already produced one)"
    )

    # Second call with the same prompt — cache HIT. The load-bearing
    # assertion: `final_output` is REHYDRATED as a TinyOutput, not left as
    # the raw dict decoded from JSONB. Without this, downstream stages
    # calling `.model_copy(update=...)` on the dict would crash.
    r2 = await wrapped(agent, "prompt-A")
    assert isinstance(r2.final_output, TinyOutput), (
        "HIT must rehydrate final_output via agent.output_type.model_validate"
    )
    assert r2.final_output == r1.final_output, (
        "Rehydrated instance must equal the original (same field values)"
    )

    # Prove HIT by counting: the inner Runner was called exactly once
    # across the two wrapped calls (only the MISS delegated).
    assert runner.calls == 1, (
        f"Runner must be called exactly once (second call is a cache HIT); got calls={runner.calls}"
    )


async def test_cache_hit_allows_pydantic_apis_downstream(
    pool: asyncpg.Pool,
) -> None:
    """After HIT, callers can invoke Pydantic APIs (model_copy) without crashing.

    This mirrors the exact call shape in `pipeline.runner._stage_summarizer`
    which does `profile.model_copy(update={"aggregate_severity": ...})`
    on `result.final_output`. If HIT returns a raw dict, this explodes.
    """
    runner = _CountingRunner(TinyOutput(severity="LOW", confidence=0.10))
    wrapped = llm_cache.wrap_runner(
        runner,
        role_for_agent=lambda a: a.name,  # type: ignore[attr-defined]
        prompt_version_for_role={"tiny": "v1"},
        pool=pool,
    )
    agent = _TinyAgent()

    await wrapped(agent, "prompt-B")  # MISS — populate cache.
    r2 = await wrapped(agent, "prompt-B")  # HIT.

    # The actual downstream usage pattern — Pydantic's `model_copy`.
    updated = r2.final_output.model_copy(update={"severity": "HIGH"})
    assert isinstance(updated, TinyOutput)
    assert updated.severity == "HIGH"
    assert updated.confidence == 0.10
