"""DeQuienes client URL-shape tests — auditors-reference alignment (RED).

These tests pin the on-the-wire URL shape the new `DeQuienesClient` must
emit after the rewrite. Every test asserts against the *outgoing HTTP
request* observed by respx — no response-model assertions here.

Alignment targets (match `/Users/mpch/repos/gov/auditors/crates/audit-tools/src/tools/dq_*.rs`):

* Base URL: `https://dequienes.cl/api` (not `api.dequienes.cl` — that host
  doesn't resolve).
* Headers: `x-api-key: <key>` AND `User-Agent: audit-agents/1.0 (DeQuienes
  Auditoria; via audit-agents)` on EVERY outgoing request.
* RUT in URL path: digits-only (DV letter stripped; dots/dashes/whitespace
  stripped). `96786880-9` → `96786880`; `79690660-K` → `79690660`;
  `96.786.880-9` → `96786880`.
* Endpoint templates:
    - `GET  /entity/{digits}`
    - `POST /entity/search`  (body: {query, strategy, limit, offset})
    - `GET  /graph/relationships/{digits}?distance=N&direction=X`
    - `POST /graph/paths`  (body: {first_list, second_list, distance})
    - `GET  /legal-events/{digits}?page=N`
    - `POST /diario-oficial/search` (body: {query, search_type, limit, offset})
    - `GET  /diario-oficial/document/{cve_id}`
    - `GET  /properties/by-owner/{digits}?page=N`
    - `GET  /vehicles/by-owner/{digits}?page=N`
    - `GET  /company-locations/by-rut/{digits}?page=N`

The tests construct the client with a respx-mocked host and drive each
method; the URL-shape assertions are on `respx.calls.last.request.url.path`
+ query params + headers.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from audit_agents.connectors.dequienes import (
    DQ_API_BASE,
    DQ_USER_AGENT,
    DeQuienesClient,
)

pytestmark = pytest.mark.asyncio


BASE_URL = "https://dequienes.test/api"


def _mk_client(**overrides: object) -> DeQuienesClient:
    """Construct a test client with disk cache pointed at a tmp area.

    The cache wiring is parameter-level — tests that don't care about it
    just pass a fresh path per call. We use the default cache bucket
    (`dequienes`) so the real code path runs.
    """
    kwargs: dict[str, object] = {
        "base_url": BASE_URL,
        "api_key": "test-key",
        "backoff_base_secs": 0.0,
    }
    kwargs.update(overrides)
    return DeQuienesClient(**kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Constants must be importable at module level.
# ---------------------------------------------------------------------------


async def test_constants_match_auditors_reference() -> None:
    """The four constants pin the client's public contract.

    Async to inherit the module-level pytestmark cleanly (the constants are
    pure module state; the coroutine does no I/O).
    """
    from audit_agents.connectors.dequienes import (
        DQ_API_BASE,
        DQ_CACHE_TTL_SECS,
        DQ_MAX_GRAPH_DISTANCE,
        DQ_MAX_LIST_SIZE,
        DQ_USER_AGENT,
    )

    assert DQ_API_BASE == "https://dequienes.cl/api"
    assert DQ_USER_AGENT == "audit-agents/1.0 (DeQuienes Auditoria; via audit-agents)"
    assert DQ_CACHE_TTL_SECS == 4 * 3600
    assert DQ_MAX_GRAPH_DISTANCE == 3
    assert DQ_MAX_LIST_SIZE == 20


# ---------------------------------------------------------------------------
# Headers — present on every request.
# ---------------------------------------------------------------------------


@respx.mock
async def test_user_agent_header_present(tmp_path: pytest.TempPathFactory) -> None:
    """Every outgoing request carries the audit-agents User-Agent."""
    route = respx.get(f"{BASE_URL}/entity/11111111").mock(
        return_value=httpx.Response(200, json={"rut": "11111111-1", "name": "A"})
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.called
    assert route.calls.last.request.headers.get("User-Agent") == DQ_USER_AGENT


@respx.mock
async def test_api_key_header_present_on_every_call(tmp_path: pytest.TempPathFactory) -> None:
    """x-api-key stays on every outgoing request."""
    route = respx.get(f"{BASE_URL}/entity/11111111").mock(
        return_value=httpx.Response(200, json={"rut": "11111111-1"})
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.calls.last.request.headers.get("x-api-key") == "test-key"


# ---------------------------------------------------------------------------
# Entity lookup — digits-only URL.
# ---------------------------------------------------------------------------


@respx.mock
async def test_entity_url_uses_digits_only(tmp_path: pytest.TempPathFactory) -> None:
    """`entity("96786880-9")` → URL path `/entity/96786880`."""
    route = respx.get(f"{BASE_URL}/entity/96786880").mock(
        return_value=httpx.Response(200, json={"rut": "96786880-9"})
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.entity("96786880-9")
    finally:
        await client.aclose()

    assert route.called, "URL path must be digits-only /entity/96786880"


@respx.mock
async def test_rut_digits_various_input_shapes(tmp_path: pytest.TempPathFactory) -> None:
    """Two input shapes (dotted, whitespace) canonicalise to the same URL.

    Both calls hit the digits-only URL `/entity/96786880`. The second call
    may be served from the disk cache (DQ_CACHE_TTL_SECS) — what matters is
    that the route was hit **at least once**; cache-bypass is verified by
    `test_dequienes_cache.py::test_cache_miss_then_hit`.
    """
    # The valid RUT 96786880-9 has DV '9'; both inputs normalise the body
    # to '96786880' so the URL path is identical whether dots are present,
    # whitespace surrounds the input, etc.
    route = respx.get(f"{BASE_URL}/entity/96786880").mock(
        return_value=httpx.Response(200, json={"rut": "96786880-9"})
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.entity("96.786.880-9")
        await client.entity("  96786880-9  ")
    finally:
        await client.aclose()

    # The canonical URL was hit at least once — both inputs routed to the
    # same digits-only URL shape (second call may be served from cache).
    assert route.call_count >= 1, "Both inputs must canonicalise to the same /entity/96786880 URL"


@respx.mock
async def test_rut_digits_strip_dv_letter_K(tmp_path: pytest.TempPathFactory) -> None:
    """A RUT whose DV is the letter `K` — DV gets stripped entirely from URL."""
    # 24136492-K is a valid RUT (modulo-11 produces K).
    route = respx.get(f"{BASE_URL}/entity/24136492").mock(
        return_value=httpx.Response(200, json={"rut": "24136492-K"})
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.entity("24136492-K")
    finally:
        await client.aclose()

    assert route.called, "K as DV letter must be stripped; URL path is digits-only"


# ---------------------------------------------------------------------------
# Graph relationships.
# ---------------------------------------------------------------------------


@respx.mock
async def test_relationships_path_is_graph_prefix(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """GET /graph/relationships/{digits}?distance=N&direction=X."""
    route = respx.get(f"{BASE_URL}/graph/relationships/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.relationships("11111111-1", distance=2, direction="IN")
    finally:
        await client.aclose()

    assert route.called
    req = route.calls.last.request
    assert req.url.params.get("distance") == "2"
    assert req.url.params.get("direction") == "IN"


@respx.mock
async def test_relationships_default_direction_is_both(
    tmp_path: pytest.TempPathFactory,
) -> None:
    route = respx.get(f"{BASE_URL}/graph/relationships/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.relationships("11111111-1")
    finally:
        await client.aclose()

    assert route.calls.last.request.url.params.get("direction") == "BOTH"


# ---------------------------------------------------------------------------
# Graph paths — POST body shape.
# ---------------------------------------------------------------------------


@respx.mock
async def test_paths_posts_to_graph_paths(tmp_path: pytest.TempPathFactory) -> None:
    """POST /graph/paths with body keys first_list / second_list / distance."""
    import json as _json

    route = respx.post(f"{BASE_URL}/graph/paths").mock(return_value=httpx.Response(200, json=[]))
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.paths(["11111111-1"], ["22222222-2"], max_hops=2)
    finally:
        await client.aclose()

    assert route.called
    body = _json.loads(route.calls.last.request.content)
    assert "first_list" in body, f"expected first_list in body, got {list(body)}"
    assert "second_list" in body
    assert "distance" in body
    assert body["distance"] == 2
    assert body["first_list"] == ["11111111-1"]
    assert body["second_list"] == ["22222222-2"]


# ---------------------------------------------------------------------------
# Assets — 3 distinct endpoints.
# ---------------------------------------------------------------------------


@respx.mock
async def test_assets_properties_path(tmp_path: pytest.TempPathFactory) -> None:
    route = respx.get(f"{BASE_URL}/properties/by-owner/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.assets_properties("11111111-1")
    finally:
        await client.aclose()

    assert route.called
    assert route.calls.last.request.url.params.get("page") == "1"


@respx.mock
async def test_assets_vehicles_path(tmp_path: pytest.TempPathFactory) -> None:
    route = respx.get(f"{BASE_URL}/vehicles/by-owner/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.assets_vehicles("11111111-1")
    finally:
        await client.aclose()

    assert route.called


@respx.mock
async def test_assets_company_locations_path(tmp_path: pytest.TempPathFactory) -> None:
    route = respx.get(f"{BASE_URL}/company-locations/by-rut/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.assets_company_locations("11111111-1")
    finally:
        await client.aclose()

    assert route.called


@respx.mock
async def test_assets_backward_compat_shim_dispatches(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """Legacy `assets(rut, kind)` still routes to the 3 new endpoints."""
    r_props = respx.get(f"{BASE_URL}/properties/by-owner/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    r_veh = respx.get(f"{BASE_URL}/vehicles/by-owner/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    r_loc = respx.get(f"{BASE_URL}/company-locations/by-rut/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.assets("11111111-1", kind="properties")
        await client.assets("11111111-1", kind="vehicles")
        await client.assets("11111111-1", kind="locations")
    finally:
        await client.aclose()

    assert r_props.called
    assert r_veh.called
    assert r_loc.called


# ---------------------------------------------------------------------------
# Diario Oficial.
# ---------------------------------------------------------------------------


@respx.mock
async def test_diario_search_path(tmp_path: pytest.TempPathFactory) -> None:
    """POST /diario-oficial/search with body {query, search_type, ...}."""
    import json as _json

    route = respx.post(f"{BASE_URL}/diario-oficial/search").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.diario_search("ACME", kind="constituciones")
    finally:
        await client.aclose()

    assert route.called
    body = _json.loads(route.calls.last.request.content)
    assert body.get("query") == "ACME"
    # Reference uses `search_type`, not `kind` — but our Python-facing
    # signature keeps `kind` for backward compat. On the wire: `search_type`.
    assert body.get("search_type") == "constituciones"


@respx.mock
async def test_diario_document_endpoint(tmp_path: pytest.TempPathFactory) -> None:
    """GET /diario-oficial/document/{cve_id} — new method."""
    route = respx.get(f"{BASE_URL}/diario-oficial/document/CVE-2020-001").mock(
        return_value=httpx.Response(200, json={"cve_id": "CVE-2020-001"})
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        doc = await client.diario_document("CVE-2020-001")
    finally:
        await client.aclose()

    assert route.called
    assert doc is not None


# ---------------------------------------------------------------------------
# Legal events — page param on GET.
# ---------------------------------------------------------------------------


@respx.mock
async def test_legal_events_page_param(tmp_path: pytest.TempPathFactory) -> None:
    route = respx.get(f"{BASE_URL}/legal-events/11111111").mock(
        return_value=httpx.Response(200, json=[])
    )
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        await client.legal_events("11111111-1", page=2)
    finally:
        await client.aclose()

    assert route.called
    assert route.calls.last.request.url.params.get("page") == "2"


# ---------------------------------------------------------------------------
# Entity 404 → "not found" sentinel (not an exception).
# ---------------------------------------------------------------------------


@respx.mock
async def test_entity_404_returns_not_found_sentinel(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """A 404 on /entity/{rut} returns a `found=False` Entity rather than raising."""
    respx.get(f"{BASE_URL}/entity/11111111").mock(return_value=httpx.Response(404))
    client = _mk_client(cache_root=tmp_path)  # type: ignore[call-arg]
    try:
        result = await client.entity("11111111-1")
    finally:
        await client.aclose()

    # Either an Entity with found=False, or a typed not-found sentinel.
    # We assert via a generic `hasattr("found") and result.found is False` shape.
    found_attr = getattr(result, "found", None)
    assert found_attr is False, "Entity 404 must surface as a sentinel (found=False), not raise"


# ---------------------------------------------------------------------------
# Base-URL default — when no override, client uses DQ_API_BASE.
# ---------------------------------------------------------------------------


async def test_default_base_url_is_auditors_reference() -> None:
    """Construction with no `base_url` kwarg defaults to `DQ_API_BASE`.

    Async to inherit the module-level pytestmark cleanly; the ctor itself
    is synchronous.
    """
    client = DeQuienesClient(api_key="k")  # type: ignore[call-arg]
    try:
        # Normalise any trailing slash for the comparison.
        assert client._base_url.rstrip("/") == DQ_API_BASE.rstrip("/")
    finally:
        await client.aclose()
