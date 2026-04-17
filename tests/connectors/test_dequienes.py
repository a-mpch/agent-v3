"""DeQuienes HTTP client tests.

Scope:
- x-api-key header present on every request
- retry on 429 → eventual 200
- retry on 5xx → eventual 200
- circuit opens after 3 consecutive 5xx within the 3-minute window
- circuit probes after the 60 s open window and re-closes on success
- when the circuit is open, calls raise CircuitOpenError WITHOUT hitting the network

The retry sequences live inline in the tests as `respx` response chains;
synthetic bodies live under `tests/fixtures/dequienes/*.json` (see the
README there).
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from audit_agents.connectors.dequienes import DeQuienesClient
from audit_agents.connectors.errors import CircuitOpenError

pytestmark = pytest.mark.asyncio


FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "dequienes"
BASE_URL = "https://dequienes.test/api"
# Digits-only URL segment that the auditors-reference client emits for the
# canonical `11111111-1` RUT (DV dropped; dots/dashes stripped).
_RUT_DIGITS = "11111111"


def _entity_body() -> dict:
    return json.loads((FIXTURE_DIR / "entity_ok.json").read_text(encoding="utf-8"))


@respx.mock
async def test_api_key_header_present(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    route = respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        return_value=httpx.Response(200, json=_entity_body())
    )
    client = DeQuienesClient(
        base_url=BASE_URL, api_key="test-key", backoff_base_secs=0.0, cache_root=tmp_path
    )
    try:
        await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.called
    assert route.calls.last.request.headers.get("x-api-key") == "test-key"


@respx.mock
async def test_retries_on_429_then_succeeds(tmp_path: Path) -> None:
    # Backoff 1s/2s/4s (up to 3 retries). We zero it out for test speed.
    route = respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        side_effect=[
            httpx.Response(429, json={"error": "rate_limited"}),
            httpx.Response(200, json=_entity_body()),
        ]
    )
    client = DeQuienesClient(
        base_url=BASE_URL, api_key="k", backoff_base_secs=0.0, cache_root=tmp_path
    )
    try:
        out = await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 2
    assert out.rut == "11111111-1"


@respx.mock
async def test_retries_on_5xx_then_succeeds(tmp_path: Path) -> None:
    route = respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        side_effect=[
            httpx.Response(500, json={"error": "boom"}),
            httpx.Response(200, json=_entity_body()),
        ]
    )
    client = DeQuienesClient(
        base_url=BASE_URL, api_key="k", backoff_base_secs=0.0, cache_root=tmp_path
    )
    try:
        out = await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 2
    assert out.rut == "11111111-1"


@respx.mock
async def test_circuit_opens_after_3_consecutive_5xx(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Three consecutive 5xx responses inside the 3-minute sliding
    window opens the circuit. With a retry budget of 3 per call, a single
    user-visible call that returns 5xx every time is enough to produce 3
    failure samples. The NEXT call must short-circuit with CircuitOpenError
    WITHOUT hitting the network (proven by asserting call_count stays at
    the count from the first invocation).
    """
    # First invocation: all 5xx (exhausts the 3-retry budget).
    route = respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        side_effect=[
            httpx.Response(500, json={"error": "a"}),
            httpx.Response(502, json={"error": "b"}),
            httpx.Response(503, json={"error": "c"}),
        ]
    )

    client = DeQuienesClient(
        base_url=BASE_URL, api_key="k", backoff_base_secs=0.0, cache_root=tmp_path
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await client.entity("11111111-1")

        # Circuit should now be open. Second call must raise without calling upstream.
        calls_before = route.call_count
        with pytest.raises(CircuitOpenError):
            await client.entity("11111111-1")
        calls_after = route.call_count

        assert calls_after == calls_before, (
            "Expected circuit-open short-circuit: no new upstream call should have been made"
        )
    finally:
        await client.aclose()


@respx.mock
async def test_circuit_probes_after_60s(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """After 60 s with the circuit open, the next call is a half-open probe.
    If it succeeds the circuit closes. We drive time via a monkeypatched
    monotonic clock."""

    clock = {"now": 1_000_000.0}

    def _fake_monotonic() -> float:
        return clock["now"]

    # Patch the circuit module's time source (canonical name `time.monotonic`
    # inside the circuit module namespace).
    from audit_agents.connectors import circuit as circuit_mod

    monkeypatch.setattr(circuit_mod, "monotonic", _fake_monotonic)

    # 3x 5xx open the circuit, then after the open window we probe with 200.
    route = respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        side_effect=[
            httpx.Response(500, json={"error": "a"}),
            httpx.Response(500, json={"error": "b"}),
            httpx.Response(500, json={"error": "c"}),
            httpx.Response(200, json=_entity_body()),
        ]
    )

    client = DeQuienesClient(
        base_url=BASE_URL, api_key="k", backoff_base_secs=0.0, cache_root=tmp_path
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await client.entity("11111111-1")

        # Immediately after opening the circuit is still open.
        with pytest.raises(CircuitOpenError):
            await client.entity("11111111-1")

        # Advance fake clock past the 60-second open window; probe must proceed.
        clock["now"] += 61.0
        out = await client.entity("11111111-1")
        assert out.rut == "11111111-1"

        # Circuit should now be closed again.
        assert route.call_count == 4
    finally:
        await client.aclose()


@respx.mock
async def test_raises_circuit_open_error_when_open(tmp_path: Path) -> None:
    """Explicit named test: CircuitOpenError is the typed error surface."""
    route = respx.get(f"{BASE_URL}/entity/{_RUT_DIGITS}").mock(
        side_effect=[
            httpx.Response(500, json={"error": "a"}),
            httpx.Response(500, json={"error": "b"}),
            httpx.Response(500, json={"error": "c"}),
        ]
    )

    client = DeQuienesClient(
        base_url=BASE_URL, api_key="k", backoff_base_secs=0.0, cache_root=tmp_path
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await client.entity("11111111-1")
        with pytest.raises(CircuitOpenError):
            await client.entity("11111111-1")
    finally:
        await client.aclose()

    assert route.call_count == 3
