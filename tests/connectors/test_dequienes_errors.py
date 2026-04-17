"""DeQuienes typed error surface tests (MEDIUM-1 + LOW-3, RED).

Replaces the raw ``httpx.HTTPStatusError`` bleed that used to leak out of
``DeQuienesClient._request`` on the two non-success paths that aren't
already typed (circuit-open). We surface:

* ``DeQuienesHTTPError(status_code, method, path, body)`` — any 4xx
  (other than 429) that isn't the ``/entity/{rut}`` 404-sentinel.
* ``RateLimitedError`` — 429 that survives the retry budget.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from audit_agents.connectors.dequienes import DeQuienesClient
from audit_agents.connectors.errors import DeQuienesHTTPError, RateLimitedError

pytestmark = pytest.mark.asyncio

BASE_URL = "https://dequienes.test/api"
_RUT_DIGITS = "11111111"


def _mk_client(tmp_path: Path, **overrides: object) -> DeQuienesClient:
    kwargs: dict[str, object] = {
        "base_url": BASE_URL,
        "api_key": "test-key",
        "backoff_base_secs": 0.0,
        "cache_root": tmp_path,
    }
    kwargs.update(overrides)
    return DeQuienesClient(**kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# MEDIUM-1 — DeQuienesHTTPError on 4xx non-404/429.
# ---------------------------------------------------------------------------


@respx.mock
async def test_400_raises_typed_dequienes_http_error(tmp_path: Path) -> None:
    """400 is a structural client error — surface a typed connector error."""
    respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        return_value=httpx.Response(400, json={"error": "bad request"})
    )
    client = _mk_client(tmp_path)
    try:
        with pytest.raises(DeQuienesHTTPError) as exc_info:
            await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert exc_info.value.status_code == 400
    # Message should contain method, path, and truncated body for logs.
    msg = str(exc_info.value)
    assert "400" in msg
    assert "GET" in msg


@respx.mock
async def test_403_raises_typed_dequienes_http_error(tmp_path: Path) -> None:
    """403 (forbidden, e.g. invalid API key) surfaces as DeQuienesHTTPError."""
    respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        return_value=httpx.Response(403, json={"error": "forbidden"})
    )
    client = _mk_client(tmp_path)
    try:
        with pytest.raises(DeQuienesHTTPError) as exc_info:
            await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert exc_info.value.status_code == 403


@respx.mock
async def test_422_raises_typed_dequienes_http_error(tmp_path: Path) -> None:
    """422 (unprocessable entity) — common for search endpoints."""
    respx.post(f"{BASE_URL}/entity/search").mock(
        return_value=httpx.Response(422, json={"error": "bad query"})
    )
    client = _mk_client(tmp_path)
    try:
        with pytest.raises(DeQuienesHTTPError) as exc_info:
            await client.search_exact("foo")
    finally:
        await client.aclose()

    assert exc_info.value.status_code == 422


@respx.mock
async def test_404_on_entity_still_returns_not_found_sentinel(tmp_path: Path) -> None:
    """MEDIUM-1 refactor must preserve the /entity/ 404-sentinel contract.

    A 404 on /entity/{rut} converts to ``DeQuienesEntity(found=False)``;
    it does NOT raise, since absence is a legitimate answer.
    """
    respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        return_value=httpx.Response(404, json={"error": "not found"})
    )
    client = _mk_client(tmp_path)
    try:
        entity = await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert entity.found is False
    assert entity.rut == "11111111-1"


# ---------------------------------------------------------------------------
# LOW-3 — RateLimitedError on 429 exhaustion.
# ---------------------------------------------------------------------------


@respx.mock
async def test_429_exhaustion_surfaces_rate_limited_error(tmp_path: Path) -> None:
    """429 on every attempt within the retry budget surfaces RateLimitedError.

    Previously the raw `httpx.HTTPStatusError` (or worse, a bare
    UnboundLocalError on `resp`) would leak out. Typed surface per
    the error taxonomy.
    """
    respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        side_effect=[
            httpx.Response(429, json={"error": "rate limited"}),
            httpx.Response(429, json={"error": "rate limited"}),
            httpx.Response(429, json={"error": "rate limited"}),
        ]
    )
    client = _mk_client(tmp_path)
    try:
        with pytest.raises(RateLimitedError):
            await client.entity("11111111-1")
    finally:
        await client.aclose()
