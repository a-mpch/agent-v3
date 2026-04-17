"""DeQuienes HTTP client.

Pure `httpx.AsyncClient` wrapper with five responsibilities:

1. **Auth.** Every request carries `x-api-key: <api_key>` AND a distinct
   `User-Agent` header. Without the UA, Cloudflare fronting the real
   DeQuienes API bot-blocks the default `python-httpx/X.Y.Z` string.
2. **URL canonicalisation.** RUTs in path positions are digits-only
   (DV + dots + dashes + whitespace stripped). The real API 404s on
   dashed RUTs; the digits-only form matches the auditors-reference
   `validate_rut`.
3. **Retry.** 429 *and* 5xx trigger a retry with backoff `[1s, 2s, 4s]`;
   the client makes at most `max_retries` total attempts. 429s do NOT
   count toward the circuit breaker — they are expected pushback from
   the 1 r/s ceiling enforced one layer up.
4. **Circuit breaker.** 3 consecutive 5xx inside the 3-minute sliding
   window opens the circuit; it re-probes after 60 s.
5. **Disk cache.** Every GET / POST response is memoised under the
   `dequienes` bucket of the process-wide `DiskCache` with the default
   TTL `DQ_CACHE_TTL_SECS = 4h`. 4xx
   responses are NOT cached.

The connector does *not* reference `TokenBucket`. The 1 r/s DeQuienes gate
lives at the Toolbox boundary; rate-limiting here would duplicate the concern
and make the retry tests flaky.

Constants (matching `/Users/mpch/repos/gov/auditors/crates/audit-tools/src/tools/dq_data.rs`):

* `DQ_API_BASE` — default base URL when no override is supplied.
* `DQ_USER_AGENT` — the UA string every outgoing request carries.
* `DQ_CACHE_TTL_SECS` — 4h default; override via `cache_ttl_secs` ctor kwarg.
* `DQ_MAX_GRAPH_DISTANCE` — clamp for `relationships()` / `paths()`.
* `DQ_MAX_LIST_SIZE` — cap for `paths()` list lengths.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import os
from pathlib import Path
from typing import Any

import httpx

from audit_agents.connectors.circuit import CircuitBreaker
from audit_agents.connectors.errors import (
    CircuitOpenError,
    DeQuienesHTTPError,
    RateLimitedError,
)
from audit_agents.connectors.types import (
    DeQuienesAsset,
    DeQuienesCandidate,
    DeQuienesCompanyLocationPage,
    DeQuienesDiarioDocument,
    DeQuienesDiarioHit,
    DeQuienesEntity,
    DeQuienesGraph,
    DeQuienesLegalEvent,
    DeQuienesPath,
    DeQuienesPropertyPage,
    DeQuienesVehiclePage,
)
from audit_agents.guards import InvalidRut
from audit_agents.primitives.disk_cache import DiskCache, make_key

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Auditors-reference constants (dq_data.rs:9-14).
# ---------------------------------------------------------------------------

DQ_API_BASE = "https://dequienes.cl/api"
DQ_USER_AGENT = "audit-agents/1.0 (DeQuienes Auditoria; via audit-agents)"
DQ_CACHE_TTL_SECS = 4 * 3600  # 4 hours
DQ_MAX_GRAPH_DISTANCE = 3
DQ_MAX_LIST_SIZE = 20

# Cache bucket name for the DiskCache.
_CACHE_BUCKET = "dequienes"

# Valid DV characters — digit or uppercase K.
_VALID_DV_CHARS = frozenset("0123456789Kk")


# ---------------------------------------------------------------------------
# RUT digit canonicaliser.
# ---------------------------------------------------------------------------


def _rut_digits(rut: str) -> str:
    """Strip a RUT to its 7-9 ASCII digits (body only) for URL-path injection.

    Accepts every canonical shape the audit-agents trust boundary produces:

    * `NNNNNNNN-K` (canonical dashed — DV is a digit OR the letter K)
    * `NN.NNN.NNN-K` (Chilean thousand-separator presentation)
    * `NNNNNNNNK` (dash-free — the shape `ministries.providers.rut` stores)
    * Surrounding whitespace (tabs / newlines also stripped)

    Per `dq_data.rs::validate_rut`, the DeQuienes API wants the RUT **body**
    only in URL paths — the DV (letter K or any single digit) is a mod-11
    check digit, not part of the identity, so we drop it for URL injection.
    9-digit bodies are valid for foreign entities (700M+ range).

    Strategy (mirrors `guards.py::_parse`):

    1. Strip whitespace + dots.
    2. If a dash is present, split on it and take the left side as the body.
    3. Else if the last char is `K`/`k`, strip it.
    4. Else assume the whole string is the body (pure-numeric dash-free
       inputs, e.g. `"11111111"`).
    5. Validate: result is 7-9 ASCII digits.

    Raises `InvalidRut` on anything that doesn't normalise cleanly.
    """
    if not isinstance(rut, str):  # defensive — tool args are typed str  # type: ignore[unreachable]
        raise InvalidRut(f"rut must be str, got {type(rut).__name__}")

    # 1. Strip whitespace + dots. Keep dashes for now — they carry
    # structural meaning (separate body from DV).
    stripped = rut.strip().replace(".", "")
    # Collapse any inner whitespace (e.g. "1234 5678-K").
    stripped = "".join(stripped.split())

    if not stripped:
        raise InvalidRut(f"rut is empty after normalisation: {rut!r}")

    # 2. Dashed form — take the left side as body, validate the right
    # side is a single DV character (0-9 or K).
    if "-" in stripped:
        body, _, dv = stripped.partition("-")
        if not dv:
            raise InvalidRut(f"rut has dash but empty DV: {rut!r}")
        if len(dv) != 1 or dv.upper() not in _VALID_DV_CHARS:
            raise InvalidRut(f"rut DV must be single 0-9 or K/k: {rut!r}")
    else:
        # 3. Dash-free. Match guards._parse semantics exactly, or the
        # real DeQuienes API 404s silently on `ministries.providers.rut`
        # shapes like "796906601" (body=79690660, DV=1).
        #
        # Rule: all-digit dash-free input that's 8 or 9 chars is the
        # "body+DV" shape the guard promotes, so strip the last char. A
        # trailing K/k likewise strips. Anything else is treated as the
        # body itself (length-checked downstream).
        if stripped[-1] in "Kk":
            body = stripped[:-1]
        elif stripped.isascii() and stripped.isdigit() and len(stripped) in (8, 9):
            # 8-char → 7-digit body + DV; 9-char → 8-digit body + DV.
            # Both are the canonical dash-free shapes the trust boundary
            # accepts via guards.
            body = stripped[:-1]
        else:
            body = stripped

    # 4. Body must be 7-9 ASCII digits.
    if not body:
        raise InvalidRut(f"rut body is empty: {rut!r}")
    if not body.isascii() or not body.isdigit():
        raise InvalidRut(f"rut body must be ASCII digits only: {rut!r}")
    if not (7 <= len(body) <= 9):
        raise InvalidRut(f"rut body must be 7-9 digits, got {len(body)}: {rut!r}")

    return body


# ---------------------------------------------------------------------------
# MOCK-mode plumbing.
# ---------------------------------------------------------------------------

_MOCK_WARNED: bool = False


def _mock_mode_enabled() -> bool:
    """Read the `DEQUIENES_MOCK` env flag at call time."""
    raw = os.environ.get("DEQUIENES_MOCK", "")
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _maybe_warn_mock_once() -> None:
    global _MOCK_WARNED
    if _MOCK_WARNED:
        return
    _MOCK_WARNED = True
    log.warning("DeQuienes client running in MOCK mode — no real API calls will be made")


def _observe_dequienes(status: str) -> None:
    try:
        from audit_agents.obs import metrics as _obs_metrics

        _obs_metrics.increment_dequienes_request(status)
    except Exception:  # pragma: no cover - defensive only
        pass


def _observe_circuit_open() -> None:
    try:
        from audit_agents.obs import metrics as _obs_metrics

        _obs_metrics.increment_dequienes_circuit_open()
    except Exception:  # pragma: no cover - defensive only
        pass


# ---------------------------------------------------------------------------
# The client.
# ---------------------------------------------------------------------------


class DeQuienesClient:
    """Thin async client over the DeQuienes REST API.

    Constructor kwargs (all keyword-only except `api_key`):

    * `base_url` — defaults to `DQ_API_BASE`. Tests override with respx host.
    * `api_key` — injected as `x-api-key` header. Required at the toolbox
      boundary; `""` is accepted for MOCK mode.
    * `backoff_base_secs` — retry sleep base. Tests set to `0.0`.
    * `max_retries` — per-call attempt cap.
    * `timeout_secs` — httpx per-request ceiling.
    * `cache_root` — override for the `DiskCache` root; defaults to
      `~/.cache/audit-agents/`.
    * `cache_ttl_secs` — override for the 4h default; tests pass `0.1` to
      force expiry.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        backoff_base_secs: float = 1.0,
        max_retries: int = 3,
        timeout_secs: float = 10.0,
        cache_root: str | os.PathLike[str] | None = None,
        cache_ttl_secs: float | None = None,
    ) -> None:
        self._base_url = (base_url or DQ_API_BASE).rstrip("/")
        self._api_key = api_key
        self._backoff_base = backoff_base_secs
        self._max_retries = max_retries
        self._mock_enabled = _mock_mode_enabled()
        if self._mock_enabled:
            _maybe_warn_mock_once()

        # Auditors-reference: every outgoing request carries User-Agent.
        # Without it, Cloudflare fronting the real API bot-blocks.
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={
                "x-api-key": api_key,
                "User-Agent": DQ_USER_AGENT,
            },
            timeout=timeout_secs,
        )
        self._breaker = CircuitBreaker(
            failure_threshold=3,
            window_secs=180.0,
            open_secs=60.0,
        )
        # DiskCache — 4h TTL matches `dq_data.rs::DQ_CACHE_TTL_SECS`.
        cache_path = Path(cache_root) if cache_root is not None else None
        self._cache: DiskCache = DiskCache(root=cache_path)
        self._cache_ttl: float = (
            float(cache_ttl_secs) if cache_ttl_secs is not None else float(DQ_CACHE_TTL_SECS)
        )

    # ------------------------------------------------------------------
    # Lifecycle.
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------
    # Core request loop with retry + circuit breaker + disk cache.
    # ------------------------------------------------------------------

    def _cache_key(self, method: str, path: str, body: Any = None) -> str:
        """Stable sha256 key — includes method, full URL, and canonical body."""
        # Absolute URL in the key so an env-level base_url flip invalidates
        # the cache cleanly (a local dev redirect would otherwise serve
        # stale production responses).
        full_url = f"{self._base_url}{path}"
        return make_key(method, full_url, body)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        if not self._breaker.allow():
            _observe_dequienes("circuit_open")
            _observe_circuit_open()
            raise CircuitOpenError(f"DeQuienes circuit is open; skipping {method} {path}")

        last_5xx: httpx.Response | None = None
        last_429: httpx.Response | None = None

        for attempt in range(self._max_retries):
            if attempt > 0:
                await asyncio.sleep(self._backoff_base * (2 ** (attempt - 1)))

            resp = await self._client.request(method, path, json=json, params=params)

            if resp.status_code == 429:
                last_429 = resp
                _observe_dequienes("429")
                continue
            if 500 <= resp.status_code < 600:
                last_5xx = resp
                self._breaker.record_failure()
                _observe_dequienes("5xx")
                continue

            # Non-retryable: success or 4xx (other than 429).
            if resp.is_success:
                self._breaker.record_success()
                _observe_dequienes("ok")
                return resp
            # 4xx other than 429 surfaces as DeQuienesHTTPError instead of raw
            # httpx.HTTPStatusError. Does not count toward the circuit.
            # Caller treats this as a structural client error and decides
            # whether to swallow (e.g. 404 on /entity/).
            _observe_dequienes("4xx")
            raise DeQuienesHTTPError(
                status_code=resp.status_code,
                method=method,
                path=path,
                body=resp.text,
            )

        # Retry budget exhausted.
        if last_5xx is not None:
            # 5xx exhaustion — keep raw httpx surface for backward-compat
            # with existing `pytest.raises(httpx.HTTPStatusError)` callers.
            last_5xx.raise_for_status()
        if last_429 is not None:
            # 429 exhaustion surfaces as RateLimitedError instead of the raw
            # httpx.HTTPStatusError that used to leak out.
            raise RateLimitedError(
                f"DeQuienes {method} {path} hit rate-limit on all {self._max_retries} attempts"
            )
        raise RuntimeError("unreachable")  # pragma: no cover

    async def _get_cached_or_fetch(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Cached GET/POST. Body must be JSON-serialisable.

        Reads the cache first (keyed by sha256(method || url || body)). On
        miss, fires the upstream and caches the decoded JSON with the
        configured TTL. Errors (4xx / 5xx / CircuitOpen) propagate without
        populating the cache.
        """
        key = self._cache_key(method, path, body={"json": json, "params": params})
        cached = self._cache.get(_CACHE_BUCKET, key)
        if cached is not None:
            return _json.loads(cached.decode("utf-8"))

        resp = await self._request(method, path, json=json, params=params)
        data = resp.json()

        self._cache.set(
            _CACHE_BUCKET,
            key,
            _json.dumps(data).encode("utf-8"),
            ttl_sec=self._cache_ttl,
        )
        return data

    # ==================================================================
    # Endpoint methods.
    # ==================================================================

    # ---- Entity -------------------------------------------------------

    async def entity(self, rut: str) -> DeQuienesEntity:
        """GET /entity/{digits}. 404 → `DeQuienesEntity(found=False)`."""
        if self._mock_enabled:
            # MOCK mode — synthesize a minimal entity envelope carrying the
            # echoed RUT so callers that read `.rut` still get the value.
            return DeQuienesEntity.model_validate({"rut": rut})

        digits = _rut_digits(rut)
        path = f"/entity/{digits}"
        key = self._cache_key("GET", path, body=None)
        cached = self._cache.get(_CACHE_BUCKET, key)
        if cached is not None:
            return DeQuienesEntity.model_validate(_json.loads(cached.decode("utf-8")))

        try:
            resp = await self._request("GET", path)
        except DeQuienesHTTPError as exc:
            if exc.status_code == 404:
                # Not-found sentinel — reference shape `{"found": false, ...}`.
                # Echo the original RUT (not the digits) so callers round-trip.
                return DeQuienesEntity.model_validate({"rut": rut, "found": False})
            raise

        data = resp.json()
        self._cache.set(
            _CACHE_BUCKET, key, _json.dumps(data).encode("utf-8"), ttl_sec=self._cache_ttl
        )
        return DeQuienesEntity.model_validate(data)

    # ---- Entity search (three strategies; all POST) -------------------

    async def _search(self, query: str, strategy: str, limit: int) -> list[DeQuienesCandidate]:
        """Internal: POST /entity/search — shared by the three strategy methods.

        Per `dq_entity.rs::execute_search`, the real API uses POST with a
        JSON body carrying `{query, strategy, limit, offset}`. Returning
        `list[DeQuienesCandidate]` paper-folds the `{results, total}`
        envelope the real API uses; callers don't need the total count at
        this layer (the resolve_supplier_rut tool only ranks `results`).
        """
        if self._mock_enabled:
            return []
        data = await self._get_cached_or_fetch(
            "POST",
            "/entity/search",
            json={"query": query, "strategy": strategy, "limit": limit},
        )
        # The real API returns `{results: [...], total: N}`; our old fixture
        # tests use a bare list. Support both by unwrapping `results` when
        # the envelope is present.
        rows = data.get("results") if isinstance(data, dict) else data
        if rows is None:
            rows = []
        return [DeQuienesCandidate.model_validate(x) for x in rows]

    async def search_exact(self, query: str) -> list[DeQuienesCandidate]:
        return await self._search(query, strategy="exact", limit=5)

    async def search_fuzzy(self, query: str) -> list[DeQuienesCandidate]:
        return await self._search(query, strategy="fuzzy", limit=10)

    async def search_prefix(self, query: str) -> list[DeQuienesCandidate]:
        return await self._search(query, strategy="prefix", limit=10)

    # ---- Graph --------------------------------------------------------

    async def relationships(
        self, rut: str, distance: int = 2, direction: str = "BOTH"
    ) -> DeQuienesGraph:
        """GET /graph/relationships/{digits}?distance=N&direction=X.

        `distance` is clamped to `DQ_MAX_GRAPH_DISTANCE` (3) per reference.

        Returns a ``DeQuienesGraph`` envelope carrying ``path_count``,
        ``relationships: list[DeQuienesEdge]``, and the ``entity_names``
        RUT→name dict (hugely useful for narrative generation).

        The returned graph is **list-like** over its edges (``len()`` /
        iteration / index-access) so pre-PR callers that treated the
        return value as ``list[DeQuienesRelationship]`` keep working.

        Response-shape handling (three variants, all accepted):

        * **Live**: ``{"pathCount": N, "relationships": [...],
          "entityNames": {...}}`` — the real API shape (see
          reports/real-drain-03aec141/_dq_raw.jsonl line 2).
        * **Rust-fixture legacy**: ``{"nodes": [...], "edges":
          [{"from","to","type"}, ...]}`` (dq_graph.rs:312-315). We map
          ``edges`` → ``relationships`` and the per-edge key rename
          (``from``/``to``/``type`` → ``source``/``target``/``label``)
          is handled by the ``DeQuienesEdge._accept_legacy_flat_shape``
          validator.
        * **Bare list**: ``list[dict]`` — wrapped into
          ``{"relationships": [...]}`` pre-validate.
        """
        if self._mock_enabled:
            return DeQuienesGraph()
        digits = _rut_digits(rut)
        clamped = max(1, min(int(distance), DQ_MAX_GRAPH_DISTANCE))
        data = await self._get_cached_or_fetch(
            "GET",
            f"/graph/relationships/{digits}",
            params={"distance": clamped, "direction": direction},
        )
        # Normalise to the live-API envelope shape before validation.
        if isinstance(data, list):
            payload: dict[str, Any] = {"relationships": data}
        elif isinstance(data, dict):
            if "relationships" in data or "pathCount" in data or "entityNames" in data:
                # Live shape — pass through.
                payload = data
            elif "edges" in data:
                # Rust-fixture shape: map `edges` → `relationships` and
                # carry through any `nodes` for entity-name extraction.
                edges = data.get("edges") or []
                names: dict[str, str] = {}
                for node in data.get("nodes") or []:
                    if isinstance(node, dict):
                        rut_key = node.get("rut")
                        name_val = node.get("name")
                        if isinstance(rut_key, str) and isinstance(name_val, str):
                            names[rut_key] = name_val
                payload = {"relationships": edges, "entityNames": names}
            else:
                payload = {"relationships": []}
        else:
            payload = {"relationships": []}
        return DeQuienesGraph.model_validate(payload)

    async def paths(
        self, list_a: list[str], list_b: list[str], max_hops: int = 3
    ) -> list[DeQuienesPath]:
        """POST /graph/paths with body {first_list, second_list, distance}.

        Matches `dq_graph.rs::execute_paths`. The Python-facing signature
        keeps `list_a`/`list_b`/`max_hops` for backward compatibility with
        the tool wrapper (`tools/dequienes.py::dq_paths`); on the
        wire they become `first_list`/`second_list`/`distance` as the
        reference expects.
        """
        if self._mock_enabled:
            return []
        clamped = max(1, min(int(max_hops), DQ_MAX_GRAPH_DISTANCE))
        data = await self._get_cached_or_fetch(
            "POST",
            "/graph/paths",
            json={
                "first_list": list_a,
                "second_list": list_b,
                "distance": clamped,
            },
        )
        # Defensive dual-parse. Reference shape is
        # ``{"paths": [{"from", "to", "hops", "nodes"}, ...]}``
        # (dq_graph.rs:499-503), but the endpoint is newer and the
        # envelope may be omitted in some deployments. Accept either.
        rows_raw: list[Any]
        if isinstance(data, dict):
            rows_raw = data.get("paths", []) or []
        elif isinstance(data, list):
            rows_raw = data
        else:
            rows_raw = []
        return [DeQuienesPath.model_validate(x) for x in rows_raw]

    # ---- Legal events + Diario Oficial --------------------------------

    async def legal_events(self, rut: str, page: int = 1) -> list[DeQuienesLegalEvent]:
        """GET /legal-events/{digits}?page=N.

        Live-API shape: ``{"legal_events": [...]}`` (see
        reports/real-drain-03aec141/_dq_raw.jsonl lines 3+7 — both
        returned ``{"legal_events": []}``). Legacy ``{"events": [...]}``
        envelope and bare-list shape are also accepted defensively.
        """
        if self._mock_enabled:
            return []
        digits = _rut_digits(rut)
        data = await self._get_cached_or_fetch(
            "GET", f"/legal-events/{digits}", params={"page": page}
        )
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            # Live envelope key first, legacy second.
            rows = data.get("legal_events") or data.get("events") or []
        else:
            rows = []
        return [DeQuienesLegalEvent.model_validate(x) for x in rows]

    async def diario_search(self, query: str, kind: str = "todos") -> list[DeQuienesDiarioHit]:
        """POST /diario-oficial/search — `kind` → `search_type` on the wire.

        The Python-facing name `kind` is retained for backward compat;
        the wire body uses `search_type` to match `dq_legal.rs`.
        """
        if self._mock_enabled:
            return []
        data = await self._get_cached_or_fetch(
            "POST",
            "/diario-oficial/search",
            json={"query": query, "search_type": kind},
        )
        rows = data if isinstance(data, list) else data.get("results", [])
        return [DeQuienesDiarioHit.model_validate(x) for x in rows]

    async def diario_document(self, cve_id: str) -> DeQuienesDiarioDocument:
        """GET /diario-oficial/document/{cve_id}."""
        if self._mock_enabled:
            return DeQuienesDiarioDocument(cve_id=cve_id)
        # Basic sanitisation — CVE IDs are alphanumeric + -._ (reference
        # `dq_legal.rs::execute_diario_document`). Reject obvious traversal.
        if not cve_id or not all(c.isalnum() or c in "-._" for c in cve_id):
            raise InvalidRut(f"invalid cve_id: {cve_id!r}")
        data = await self._get_cached_or_fetch("GET", f"/diario-oficial/document/{cve_id}")
        return DeQuienesDiarioDocument.model_validate(data)

    # ---- Assets — three distinct endpoints ----------------------------

    async def assets_properties(self, rut: str, page: int = 1) -> DeQuienesPropertyPage:
        """GET /properties/by-owner/{digits}?page=N → envelope page.

        Live-API shape: ``{"totalCount": N, "properties": [...]}`` (see
        reports/real-drain-03aec141/_dq_raw.jsonl lines 4 + 8). Legacy
        bare-list is also accepted for defensive forward-compat.
        """
        if self._mock_enabled:
            return DeQuienesPropertyPage()
        digits = _rut_digits(rut)
        data = await self._get_cached_or_fetch(
            "GET", f"/properties/by-owner/{digits}", params={"page": page}
        )
        if isinstance(data, list):
            payload: dict[str, Any] = {"properties": data}
        elif isinstance(data, dict):
            payload = data
        else:
            payload = {}
        return DeQuienesPropertyPage.model_validate(payload)

    async def assets_vehicles(self, rut: str, page: int = 1) -> DeQuienesVehiclePage:
        """GET /vehicles/by-owner/{digits}?page=N → envelope page.

        Envelope key assumed to be ``vehicles`` (mirrors ``properties``
        pending a live-drain probe against a RUT with vehicle records).
        """
        if self._mock_enabled:
            return DeQuienesVehiclePage()
        digits = _rut_digits(rut)
        data = await self._get_cached_or_fetch(
            "GET", f"/vehicles/by-owner/{digits}", params={"page": page}
        )
        if isinstance(data, list):
            payload: dict[str, Any] = {"vehicles": data}
        elif isinstance(data, dict):
            payload = data
        else:
            payload = {}
        return DeQuienesVehiclePage.model_validate(payload)

    async def assets_company_locations(
        self, rut: str, page: int = 1
    ) -> DeQuienesCompanyLocationPage:
        """GET /company-locations/by-rut/{digits}?page=N → envelope page.

        Envelope key assumed to be ``locations`` (mirrors ``properties``
        pending a live-drain probe against a RUT with location records).
        """
        if self._mock_enabled:
            return DeQuienesCompanyLocationPage()
        digits = _rut_digits(rut)
        data = await self._get_cached_or_fetch(
            "GET", f"/company-locations/by-rut/{digits}", params={"page": page}
        )
        if isinstance(data, list):
            payload: dict[str, Any] = {"locations": data}
        elif isinstance(data, dict):
            payload = data
        else:
            payload = {}
        return DeQuienesCompanyLocationPage.model_validate(payload)

    async def assets(self, rut: str, kind: str = "properties") -> list[DeQuienesAsset]:
        """Backward-compat shim: dispatches on `kind` to the three new methods.

        Returns a **flat list** by unwrapping the envelope page object, so
        the `dq_assets` `@function_tool` still ships the LLM a list of rows and
        callers that do ``len(result)`` keep working. The three ``assets_*``
        methods above now return envelope pages; this shim flattens them.
        """
        kind_lc = kind.lower()
        if kind_lc == "properties":
            return list((await self.assets_properties(rut)).properties)
        if kind_lc == "vehicles":
            return list((await self.assets_vehicles(rut)).vehicles)
        if kind_lc in ("locations", "company_locations", "company-locations"):
            return list((await self.assets_company_locations(rut)).locations)
        raise ValueError(
            f"unknown assets kind {kind!r}; expected properties / vehicles / locations"
        )


__all__ = [
    "DQ_API_BASE",
    "DQ_CACHE_TTL_SECS",
    "DQ_MAX_GRAPH_DISTANCE",
    "DQ_MAX_LIST_SIZE",
    "DQ_USER_AGENT",
    "DeQuienesClient",
    "_rut_digits",
]
