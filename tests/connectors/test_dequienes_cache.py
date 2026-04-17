"""DeQuienes client disk-cache integration tests (RED).

Per the tool contract and the auditors-reference `DqCache`, each DeQuienes response
is cached with a 4-hour TTL. The cache key is `sha256(method || url ||
canonical_body_json)` — i.e. the `primitives.disk_cache.make_key` hash.
These tests drive the client with a tmp-path DiskCache and count upstream
calls via respx to prove cache hits/misses.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from audit_agents.connectors.dequienes import DeQuienesClient

pytestmark = pytest.mark.asyncio


BASE_URL = "https://dequienes.test/api"


def _mk_client(tmp_path: object, **overrides: object) -> DeQuienesClient:
    kwargs: dict[str, object] = {
        "base_url": BASE_URL,
        "api_key": "test-key",
        "backoff_base_secs": 0.0,
        "cache_root": tmp_path,
    }
    kwargs.update(overrides)
    return DeQuienesClient(**kwargs)  # type: ignore[arg-type]


@respx.mock
async def test_cache_miss_then_hit(tmp_path: pytest.TempPathFactory) -> None:
    """First call hits the API; second identical call is served from cache."""
    route = respx.get(f"{BASE_URL}/entity/11111111").mock(
        return_value=httpx.Response(200, json={"rut": "11111111-1", "name": "A"})
    )
    client = _mk_client(tmp_path)
    try:
        await client.entity("11111111-1")
        await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 1, (
        f"expected 1 upstream call (second call served from cache), got {route.call_count}"
    )


@respx.mock
async def test_cache_key_includes_url(tmp_path: pytest.TempPathFactory) -> None:
    """Distinct URLs produce distinct cache entries — no collision."""
    r1 = respx.get(f"{BASE_URL}/entity/11111111").mock(
        return_value=httpx.Response(200, json={"rut": "11111111-1"})
    )
    r2 = respx.get(f"{BASE_URL}/entity/22222222").mock(
        return_value=httpx.Response(200, json={"rut": "22222222-2"})
    )
    client = _mk_client(tmp_path)
    try:
        await client.entity("11111111-1")
        await client.entity("22222222-2")
        # Each should only have been hit once — both rely on independent
        # cache entries.
        await client.entity("11111111-1")
        await client.entity("22222222-2")
    finally:
        await client.aclose()

    assert r1.call_count == 1, f"r1 miss+hit: expected 1 upstream, got {r1.call_count}"
    assert r2.call_count == 1, f"r2 miss+hit: expected 1 upstream, got {r2.call_count}"


@respx.mock
async def test_cache_ttl_expiry(tmp_path: pytest.TempPathFactory) -> None:
    """When the TTL window elapses, the next call re-fetches from the API."""
    route = respx.get(f"{BASE_URL}/entity/11111111").mock(
        return_value=httpx.Response(200, json={"rut": "11111111-1"})
    )
    # Override TTL to 100ms for this test.
    client = _mk_client(tmp_path, cache_ttl_secs=0.1)  # type: ignore[arg-type]
    try:
        await client.entity("11111111-1")
        # Sleep past the TTL so lazy eviction kicks in on the next get.
        await asyncio.sleep(0.15)
        await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 2, (
        f"expected 2 upstream calls (cache expired between them), got {route.call_count}"
    )


@respx.mock
async def test_cache_miss_on_error(tmp_path: pytest.TempPathFactory) -> None:
    """A 4xx (non-retryable) does not populate the cache — next call retries.

    MEDIUM-3: the 400 is now a typed ``DeQuienesHTTPError``; the test
    asserts the typed exception AND its status code rather than using a
    broad ``suppress(Exception)`` (which silently swallowed real bugs).
    """
    from audit_agents.connectors.errors import DeQuienesHTTPError

    route = respx.get(f"{BASE_URL}/entity/11111111").mock(
        side_effect=[
            httpx.Response(400, json={"error": "bad"}),
            httpx.Response(200, json={"rut": "11111111-1"}),
        ]
    )

    client = _mk_client(tmp_path)
    try:
        # First call: the 400 must raise DeQuienesHTTPError with the
        # right status code; it must NOT be cached.
        with pytest.raises(DeQuienesHTTPError) as exc_info:
            await client.entity("11111111-1")
        assert exc_info.value.status_code == 400
        # Second call: should produce a fresh upstream call.
        result = await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 2, (
        f"error response must not be cached; expected 2 upstream calls, got {route.call_count}"
    )
    # Positive assertion — sanity: the 200 payload actually reached us.
    assert getattr(result, "rut", None) == "11111111-1"
