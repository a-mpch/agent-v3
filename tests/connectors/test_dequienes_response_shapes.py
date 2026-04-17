"""DeQuienes response-shape parsing tests (HIGH-2 + HIGH-3, RED).

The real DeQuienes API returns envelope-shaped payloads for graph
endpoints that the Python client previously ignored — silently returning
empty lists. These tests pin the contract down with fixtures drawn from
the Rust auditors-reference
(``/Users/mpch/repos/gov/auditors/crates/audit-tools/src/tools/dq_graph.rs``).

HIGH-2 — ``/graph/relationships/{rut}`` returns ``{"nodes": [...],
"edges": [...]}``. Each ``edge`` is ``{"from", "to", "type"}`` (no per-
edge distance). Client must transform ``edges`` into
``list[DeQuienesRelationship]``.

HIGH-3 — ``/graph/paths`` returns either ``{"paths": [{"from", "to",
"hops"}, ...]}`` (reference shape, dq_graph.rs:499-503) or a bare
``list[dict]``. Client must accept both.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from audit_agents.connectors.dequienes import DeQuienesClient

pytestmark = pytest.mark.asyncio

BASE_URL = "https://dequienes.test/api"


def _mk_client(tmp_path: Path) -> DeQuienesClient:
    return DeQuienesClient(
        base_url=BASE_URL,
        api_key="test-key",
        backoff_base_secs=0.0,
        cache_root=tmp_path,
    )


# ---------------------------------------------------------------------------
# HIGH-2 — /graph/relationships/{rut} envelope shape.
# ---------------------------------------------------------------------------


@respx.mock
async def test_relationships_parses_nodes_edges_envelope(tmp_path: Path) -> None:
    """Real API returns ``{"nodes": [...], "edges": [...]}``.

    Each edge has ``from``/``to``/``type`` keys. The client must map these
    to ``DeQuienesRelationship(source_rut, target_rut, relationship)``.
    Mirrors ``dq_graph.rs:312-315``.
    """
    route = respx.get(f"{BASE_URL}/graph/relationships/12345678").mock(
        return_value=httpx.Response(
            200,
            json={
                "nodes": [
                    {"rut": "12345678", "name": "Entity A"},
                    {"rut": "87654321", "name": "Entity B"},
                ],
                "edges": [
                    {"from": "12345678", "to": "87654321", "type": "director"},
                    {"from": "12345678", "to": "99999999", "type": "shareholder"},
                ],
            },
        )
    )
    client = _mk_client(tmp_path)
    try:
        rows = await client.relationships("12345678-5")
    finally:
        await client.aclose()

    assert route.call_count == 1
    # HIGH-2: edges must be parsed into non-empty list.
    assert len(rows) == 2, f"expected 2 relationships from edges, got {len(rows)}"
    # Field mapping: from → source_rut, to → target_rut, type → relationship.
    assert rows[0].source_rut == "12345678"
    assert rows[0].target_rut == "87654321"
    assert rows[0].relationship == "director"
    assert rows[1].source_rut == "12345678"
    assert rows[1].target_rut == "99999999"
    assert rows[1].relationship == "shareholder"


@respx.mock
async def test_relationships_empty_edges_yields_empty_list(tmp_path: Path) -> None:
    """``{"nodes": [...], "edges": []}`` must yield an empty list, not raise."""
    respx.get(f"{BASE_URL}/graph/relationships/12345678").mock(
        return_value=httpx.Response(200, json={"nodes": [], "edges": []})
    )
    client = _mk_client(tmp_path)
    try:
        rows = await client.relationships("12345678-5")
    finally:
        await client.aclose()

    assert rows == []


@respx.mock
async def test_relationships_missing_edges_key_yields_empty_list(tmp_path: Path) -> None:
    """Upstream occasionally omits ``edges`` entirely — still safe to empty."""
    respx.get(f"{BASE_URL}/graph/relationships/12345678").mock(
        return_value=httpx.Response(200, json={"nodes": [{"rut": "12345678"}]})
    )
    client = _mk_client(tmp_path)
    try:
        rows = await client.relationships("12345678-5")
    finally:
        await client.aclose()

    assert rows == []


@respx.mock
async def test_relationships_accepts_bare_list_legacy_shape(tmp_path: Path) -> None:
    """Legacy fixture tests pass a bare ``list[dict]`` — still supported."""
    respx.get(f"{BASE_URL}/graph/relationships/12345678").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "source_rut": "12345678",
                    "target_rut": "87654321",
                    "relationship": "director",
                    "distance": 1,
                }
            ],
        )
    )
    client = _mk_client(tmp_path)
    try:
        rows = await client.relationships("12345678-5")
    finally:
        await client.aclose()

    assert len(rows) == 1
    assert rows[0].source_rut == "12345678"
    assert rows[0].target_rut == "87654321"
    assert rows[0].relationship == "director"


@respx.mock
async def test_relationships_edge_without_distance_parses_ok(tmp_path: Path) -> None:
    """Edges from real API don't carry per-edge ``distance``.

    HIGH-2 requires ``DeQuienesRelationship.distance`` to be optional.
    The graph distance is a query-param, not a per-edge property.
    """
    respx.get(f"{BASE_URL}/graph/relationships/12345678").mock(
        return_value=httpx.Response(
            200,
            json={
                "edges": [{"from": "12345678", "to": "87654321", "type": "director"}],
            },
        )
    )
    client = _mk_client(tmp_path)
    try:
        rows = await client.relationships("12345678-5")
    finally:
        await client.aclose()

    assert len(rows) == 1
    # Distance field must be None (not required) for parsed-from-edges rows.
    assert rows[0].distance is None


# ---------------------------------------------------------------------------
# HIGH-3 — /graph/paths accepts both envelope and bare list.
# ---------------------------------------------------------------------------


@respx.mock
async def test_paths_parses_envelope_shape(tmp_path: Path) -> None:
    """Reference shape ``{"paths": [{"from", "to", "hops", "nodes"}, ...]}``.

    Mirrors ``dq_graph.rs:499-503``. The client must unwrap the envelope.
    """
    respx.post(f"{BASE_URL}/graph/paths").mock(
        return_value=httpx.Response(
            200,
            json={
                "paths": [
                    {
                        "from_rut": "12345678",
                        "to_rut": "87654321",
                        "hops": 2,
                        "nodes": ["12345678", "55555555", "87654321"],
                    },
                    {
                        "from_rut": "12345678",
                        "to_rut": "99999999",
                        "hops": 3,
                        "nodes": ["12345678", "55555555", "77777777", "99999999"],
                    },
                ]
            },
        )
    )
    client = _mk_client(tmp_path)
    try:
        rows = await client.paths(["12345678-5"], ["87654321-4"])
    finally:
        await client.aclose()

    assert len(rows) == 2
    assert rows[0].from_rut == "12345678"
    assert rows[0].to_rut == "87654321"
    assert rows[0].hops == 2
    assert rows[1].hops == 3


@respx.mock
async def test_paths_parses_bare_list_shape(tmp_path: Path) -> None:
    """Client must also accept a bare ``list[dict]`` of path rows."""
    respx.post(f"{BASE_URL}/graph/paths").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "from_rut": "12345678",
                    "to_rut": "87654321",
                    "hops": 1,
                    "nodes": ["12345678", "87654321"],
                }
            ],
        )
    )
    client = _mk_client(tmp_path)
    try:
        rows = await client.paths(["12345678-5"], ["87654321-4"])
    finally:
        await client.aclose()

    assert len(rows) == 1
    assert rows[0].hops == 1


@respx.mock
async def test_paths_empty_envelope_yields_empty_list(tmp_path: Path) -> None:
    """``{"paths": []}`` must yield an empty list without raising."""
    respx.post(f"{BASE_URL}/graph/paths").mock(return_value=httpx.Response(200, json={"paths": []}))
    client = _mk_client(tmp_path)
    try:
        rows = await client.paths(["12345678-5"], ["87654321-4"])
    finally:
        await client.aclose()

    assert rows == []
