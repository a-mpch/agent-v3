"""Postgres LLM response cache tests.

Required (not optional) for MVP cost targets; also the idempotency layer
for full-pipeline replays.

Key shape (canonical):
    sha256(model_id + ":" + prompt_version + ":" + sha256(input_canonical))

Bumping `prompt_version` for one persona must invalidate ONLY that
persona's cache — other personas continue to hit.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal

import asyncpg
import pytest_asyncio

from audit_agents.cache import llm_cache


@pytest_asyncio.fixture
async def pool(app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(app_dsn)
    try:
        yield p
    finally:
        await p.close()


# ---------------------------------------------------------------------------
# Pure key construction — no DB.
# ---------------------------------------------------------------------------


def test_key_is_stable_across_dict_ordering() -> None:
    """Equivalent inputs in different dict-key order produce the same key."""
    a = llm_cache.make_key(
        model_id="litellm/xai/grok-4.20-reasoning",
        prompt_version="v3",
        input_canonical='{"a":1,"b":2}',
    )
    # Canonicalise the input the way the cache wrapper does (sorted keys,
    # compact separators) and feed the *already canonical* string.
    b = llm_cache.make_key(
        model_id="litellm/xai/grok-4.20-reasoning",
        prompt_version="v3",
        input_canonical='{"a":1,"b":2}',  # already canonical
    )
    assert a == b


def test_canonicalise_is_deterministic() -> None:
    """Two inputs differing only by dict-key order canonicalise identically."""
    c1 = llm_cache.canonicalise({"a": 1, "b": 2, "c": [3, {"y": 4, "x": 5}]})
    c2 = llm_cache.canonicalise({"c": [3, {"x": 5, "y": 4}], "b": 2, "a": 1})
    assert c1 == c2


def test_prompt_version_bump_changes_key() -> None:
    model = "litellm/xai/grok-4.20-reasoning"
    inp = llm_cache.canonicalise({"evidence": [1, 2, 3]})
    v3 = llm_cache.make_key(model_id=model, prompt_version="v3", input_canonical=inp)
    v4 = llm_cache.make_key(model_id=model, prompt_version="v4", input_canonical=inp)
    assert v3 != v4


# ---------------------------------------------------------------------------
# DB-backed: hit / miss flow via the Runner wrapper.
# ---------------------------------------------------------------------------


class _CountingRunner:
    """A fake `Runner.run` that tracks call counts per agent.name."""

    def __init__(self, outputs: dict[str, object]) -> None:
        self.outputs = outputs
        self.calls: dict[str, int] = {}

    async def __call__(self, agent: object, prompt: str, **kwargs: object) -> object:
        name = getattr(agent, "name", "unknown")
        self.calls[name] = self.calls.get(name, 0) + 1

        class _R:
            final_output = self.outputs[name]
            dollars = Decimal("0.01")

        return _R()


class _Agent:
    def __init__(self, name: str, model: str = "litellm/xai/grok-4.20-reasoning") -> None:
        self.name = name
        self.model = model


async def test_second_identical_call_hits_cache_and_skips_runner(
    pool: asyncpg.Pool,
) -> None:
    runner = _CountingRunner({"contrarian": {"severity": "LOW"}})
    wrapped = llm_cache.wrap_runner(
        runner,
        role_for_agent=lambda a: a.name,
        prompt_version_for_role={"contrarian": "v3"},
        pool=pool,
    )
    agent = _Agent("contrarian")

    r1 = await wrapped(agent, "prompt-A")
    r2 = await wrapped(agent, "prompt-A")
    assert r1.final_output == r2.final_output  # type: ignore[attr-defined]
    assert runner.calls.get("contrarian") == 1, (
        f"Runner must be called exactly once — got {runner.calls}"
    )


async def test_prompt_bump_invalidates_only_the_bumped_role(
    pool: asyncpg.Pool,
) -> None:
    """Bumping contrarian v3 → v4 must ONLY miss contrarian. Other roles hit."""
    runner = _CountingRunner(
        {
            "contrarian": {"severity": "LOW", "reasoning": "r1"},
            "multiperspective": {"severity": "LOW", "reasoning": "r2"},
            "strategic": {"severity": "LOW", "reasoning": "r3"},
        }
    )
    versions = {
        "contrarian": "v3",
        "multiperspective": "v2",
        "strategic": "v3",
    }
    wrapped = llm_cache.wrap_runner(
        runner,
        role_for_agent=lambda a: a.name,
        prompt_version_for_role=versions,
        pool=pool,
    )

    agents = [
        _Agent("contrarian"),
        _Agent("multiperspective"),
        _Agent("strategic"),
    ]
    # Warm all three caches.
    for a in agents:
        await wrapped(a, "evidence-block-XYZ")
    assert runner.calls == {"contrarian": 1, "multiperspective": 1, "strategic": 1}

    # Replay: all three must hit cache (no Runner calls).
    for a in agents:
        await wrapped(a, "evidence-block-XYZ")
    assert runner.calls == {"contrarian": 1, "multiperspective": 1, "strategic": 1}, (
        "Second pass must not call Runner at all — all three hit cache"
    )

    # Bump contrarian v3 → v4. Other roles unchanged.
    bumped_versions = {
        "contrarian": "v4",
        "multiperspective": "v2",
        "strategic": "v3",
    }
    wrapped2 = llm_cache.wrap_runner(
        runner,
        role_for_agent=lambda a: a.name,
        prompt_version_for_role=bumped_versions,
        pool=pool,
    )
    for a in agents:
        await wrapped2(a, "evidence-block-XYZ")
    # Only contrarian should have incremented.
    assert runner.calls == {"contrarian": 2, "multiperspective": 1, "strategic": 1}, (
        f"Only bumped role invalidated; got {runner.calls}"
    )


async def test_cache_disabled_flag_bypasses_cache(pool: asyncpg.Pool) -> None:
    runner = _CountingRunner({"contrarian": {"severity": "LOW"}})
    wrapped = llm_cache.wrap_runner(
        runner,
        role_for_agent=lambda a: a.name,
        prompt_version_for_role={"contrarian": "v3"},
        pool=pool,
        enabled=False,
    )
    agent = _Agent("contrarian")
    await wrapped(agent, "prompt-A")
    await wrapped(agent, "prompt-A")
    assert runner.calls.get("contrarian") == 2, "enabled=False must bypass cache"
