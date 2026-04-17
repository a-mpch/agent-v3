"""DeQuienes MOCK mode — zero network calls when DEQUIENES_MOCK=1.

The deploy smoke test runs `audit-agents` inside a Docker container
without a real DeQuienes API key. Setting `DEQUIENES_MOCK=1` (or
`true`) must make every endpoint method return a canned empty
response and emit exactly zero HTTP requests.

Additional invariants:
* A single "MOCK mode" warning is logged per process lifetime on
  first construction.
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
import respx

pytestmark = pytest.mark.asyncio


BASE_URL = "https://dequienes.test/api"
# Digits-only URL segment matching the auditors-reference URL shape.
_RUT_DIGITS = "11111111"


@respx.mock
async def test_mock_mode_entity_makes_no_http_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from audit_agents.connectors.dequienes import DeQuienesClient

    monkeypatch.setenv("DEQUIENES_MOCK", "1")
    route = respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        return_value=httpx.Response(500, json={"error": "should-not-be-called"})
    )
    client = DeQuienesClient(base_url=BASE_URL, api_key="", backoff_base_secs=0.0)
    try:
        result = await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 0, "mock mode must not make any HTTP requests"
    # Canned empty-ish response — the entity has a RUT echo but no data.
    assert result.rut == "11111111-1"


@respx.mock
async def test_mock_mode_relationships_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from audit_agents.connectors.dequienes import DeQuienesClient

    monkeypatch.setenv("DEQUIENES_MOCK", "1")
    route = respx.get(f"{BASE_URL}/graph/relationships/{_RUT_DIGITS}").mock(
        return_value=httpx.Response(500)
    )
    client = DeQuienesClient(base_url=BASE_URL, api_key="", backoff_base_secs=0.0)
    try:
        result = await client.relationships("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 0
    assert result == []


@respx.mock
async def test_mock_mode_paths_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    from audit_agents.connectors.dequienes import DeQuienesClient

    monkeypatch.setenv("DEQUIENES_MOCK", "1")
    route = respx.post(f"{BASE_URL}/graph/paths").mock(return_value=httpx.Response(500))
    client = DeQuienesClient(base_url=BASE_URL, api_key="", backoff_base_secs=0.0)
    try:
        result = await client.paths(["11111111-1"], ["22222222-2"])
    finally:
        await client.aclose()

    assert route.call_count == 0
    assert result == []


@respx.mock
async def test_mock_mode_legal_events_and_assets_return_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from audit_agents.connectors.dequienes import DeQuienesClient

    monkeypatch.setenv("DEQUIENES_MOCK", "1")
    r1 = respx.get(f"{BASE_URL}/legal-events/{_RUT_DIGITS}").mock(return_value=httpx.Response(500))
    r2 = respx.get(f"{BASE_URL}/properties/by-owner/{_RUT_DIGITS}").mock(
        return_value=httpx.Response(500)
    )

    client = DeQuienesClient(base_url=BASE_URL, api_key="", backoff_base_secs=0.0)
    try:
        le = await client.legal_events("11111111-1")
        assets = await client.assets("11111111-1", kind="properties")
    finally:
        await client.aclose()

    assert r1.call_count == 0
    assert r2.call_count == 0
    assert le == []
    assert assets == []


@respx.mock
async def test_mock_mode_search_endpoints_return_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from audit_agents.connectors.dequienes import DeQuienesClient

    monkeypatch.setenv("DEQUIENES_MOCK", "1")
    r1 = respx.post(f"{BASE_URL}/entity/search").mock(return_value=httpx.Response(500))
    r2 = respx.post(f"{BASE_URL}/diario-oficial/search").mock(return_value=httpx.Response(500))

    client = DeQuienesClient(base_url=BASE_URL, api_key="", backoff_base_secs=0.0)
    try:
        exact = await client.search_exact("ACME SPA")
        fuzzy = await client.search_fuzzy("ACME SPA")
        prefix = await client.search_prefix("ACME")
        diario = await client.diario_search("ACME")
    finally:
        await client.aclose()

    assert r1.call_count == 0
    assert r2.call_count == 0
    assert exact == fuzzy == prefix == diario == []


@respx.mock
async def test_mock_mode_without_flag_still_hits_network(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Sanity check — without the flag the connector must hit the network.

    Guards against a future regression where the mock shortcut
    becomes unconditional.
    """
    from audit_agents.connectors.dequienes import DeQuienesClient

    monkeypatch.delenv("DEQUIENES_MOCK", raising=False)
    route = respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        return_value=httpx.Response(200, json={"rut": "11111111-1", "name": "Test"})
    )
    client = DeQuienesClient(
        base_url=BASE_URL, api_key="k", backoff_base_secs=0.0, cache_root=tmp_path
    )
    try:
        await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 1


async def test_mock_mode_warning_logged_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """First construction in MOCK mode emits exactly one WARNING."""
    # Clear the module-level "warned-once" sentinel so this test does
    # not ride atop a prior test's log.
    import audit_agents.connectors.dequienes as dq_mod

    if hasattr(dq_mod, "_MOCK_WARNED"):
        dq_mod._MOCK_WARNED = False  # type: ignore[attr-defined]

    monkeypatch.setenv("DEQUIENES_MOCK", "1")
    caplog.set_level(logging.WARNING, logger="audit_agents.connectors.dequienes")

    from audit_agents.connectors.dequienes import DeQuienesClient

    c1 = DeQuienesClient(base_url=BASE_URL, api_key="", backoff_base_secs=0.0)
    c2 = DeQuienesClient(base_url=BASE_URL, api_key="", backoff_base_secs=0.0)
    try:
        mock_lines = [record for record in caplog.records if "MOCK mode" in record.message]
        assert len(mock_lines) == 1, (
            f"expected exactly one MOCK-mode warning, got {len(mock_lines)}"
        )
    finally:
        await c1.aclose()
        await c2.aclose()
