"""Ministries asyncpg connector.

Read-only session enforcement lives at the Postgres layer.

Exposes four queries:

- `ubo_paths_lookup(rut, max_hops)` — fixture-mode read against the
  synthetic `ubo_paths` table owned by the external
  `populate-family.py` ETL.
- `list_family_conflicts(rut)` — fixture-mode read against the
  `v_all_family_conflicts` view filtered by provider_rut.
- `ubo_paths_real(provider_rut, *, max_depth=5)` — real-schema read
  against `ministries.ubo_paths`. Returns
  `RealOwnershipPath` rows; tolerates both dashed and dash-free RUT
  storage formats.
- `provider_alerts_real(provider_rut, *, period_year, link_types)` —
  real-schema read against `ministries.provider_alerts`. Replaces the
  `v_all_family_conflicts` path for live data (the view does
  not exist upstream; alerts are pre-computed per link_type).

The `*_real` variants and the fixture variants both live on the same
class. The mode flag picks which pair to call from the pipeline; both are
available and exercise independent schemas + fixtures.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from audit_agents.connectors.errors import UpstreamWriteAttempted
from audit_agents.connectors.real_types import (
    RealOwnershipPath,
    RealProvider,
    RealProviderAlert,
    coerce_record,
)
from audit_agents.connectors.types import FamilyConflictRow, OwnershipPath
from audit_agents.guards import normalize_rut

# Fixed source label for the upstream_query_duration histogram —
# prevents a typo on one call site from producing a phantom `source=`
# value in Prometheus.
_SOURCE = "ministries"


def _observe_query_duration(method: str, seconds: float) -> None:
    """Record one ``upstream_query_duration_seconds`` observation.

    Lazy-imported to keep the connector module free of a direct
    top-level dependency on ``obs.metrics``. This matches the pattern
    already used in ``dequienes.py`` and keeps
    ``tests/config/test_no_network_during_import.py`` green — that
    test purges and re-imports ``audit_agents.*`` modules, and a
    top-level re-import of ``obs.metrics`` would duplicate its
    Prometheus registrations.
    """
    try:
        from audit_agents.obs import metrics as _obs_metrics

        _obs_metrics.observe_upstream_query_duration(_SOURCE, method, seconds)
    except Exception:  # pragma: no cover - defensive only
        pass


async def _register_json_codecs(conn: asyncpg.Connection) -> None:
    """Decode JSONB columns as native Python lists/dicts on read.

    Real `ministries.ubo_paths.path_ruts` / `path_names` are JSONB;
    without a codec asyncpg surfaces them as raw JSON strings. The
    Pydantic models declare `list[str]`, so a string won't pass validation.
    Registering a decoder at connection setup is the standard asyncpg
    pattern for this.

    We register a no-op encoder too so any future INSERT attempt doesn't blow
    up before the database rejects it — asyncpg requires a bidirectional codec.
    """
    await conn.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )
    await conn.set_type_codec(
        "json",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )


class MinistriesRepo:
    def __init__(self, dsn: str, *, pool_size: int = 2) -> None:
        self._dsn = dsn
        self._pool_size = pool_size
        self._pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=1,
            max_size=self._pool_size,
            server_settings={"default_transaction_read_only": "on"},
            init=_register_json_codecs,
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def healthcheck(self) -> None:
        """`SELECT 1` probe — see `ChilecompraRepo.healthcheck` for rationale."""
        assert self._pool is not None, "call connect() first"
        async with self._pool.acquire() as conn:
            await conn.fetchval("SELECT 1")

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        assert self._pool is not None, "call connect() first"
        async with self._pool.acquire() as conn:
            try:
                yield conn
            except asyncpg.ReadOnlySQLTransactionError as exc:  # pragma: no cover
                raise UpstreamWriteAttempted(str(exc)) from exc

    async def ubo_paths_lookup(self, rut: str, max_hops: int = 3) -> list[OwnershipPath]:
        """All rows of `ubo_paths` for `rut` within `max_hops`."""
        sql = """
            SELECT supplier_rut,
                   owner_rut,
                   owner_name,
                   role,
                   ownership_pct,
                   hops,
                   path_description
              FROM ubo_paths
             WHERE supplier_rut = $1
               AND hops         <= $2
             ORDER BY hops, owner_rut
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, rut, max_hops)
        result: list[OwnershipPath] = []
        for r in rows:
            d = dict(r)
            if d.get("ownership_pct") is not None:
                d["ownership_pct"] = float(d["ownership_pct"])
            result.append(OwnershipPath.model_validate(d))
        return result

    async def list_family_conflicts(self, rut: str) -> list[FamilyConflictRow]:
        """Flag any conflict-of-interest row where `rut` is the provider."""
        sql = """
            SELECT family_rut,
                   provider_rut,
                   employee_rut,
                   employee_name,
                   employee_org,
                   relationship,
                   path_description
              FROM v_all_family_conflicts
             WHERE provider_rut = $1
             ORDER BY employee_rut
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, rut)
        return [FamilyConflictRow.model_validate(dict(r)) for r in rows]

    # ------------------------------------------------------------------
    # Real-schema variants.
    #
    # Both methods are pure SELECT against read-only upstreams.
    # RUTs are accepted in any presentation form (dashed / dash-free /
    # with dots) and are normalised twice:
    #
    #   1. Input is passed through `normalize_rut` to produce the
    #      canonical dashed form for the query.
    #   2. The WHERE clause matches BOTH the dashed and the dash-free
    #      spellings (IN ($1, $2)) because the real upstream loader
    #      stores dash-free (e.g. ``79690660K``) but a row that came
    #      in through a different path may still carry the dash. This
    #      is a safety net, not a guess — the cost is a cheap OR on
    #      an indexed column.
    #   3. Output rows are validated through the Pydantic models
    #      (`RealOwnershipPath` / `RealProviderAlert`) which normalise
    #      every RUT column on the way out, so callers never see the
    #      dash-free form.
    # ------------------------------------------------------------------

    async def ubo_paths_real(
        self,
        provider_rut: str,
        *,
        max_depth: int = 5,
    ) -> list[RealOwnershipPath]:
        """Query real `ministries.ubo_paths` keyed by provider_rut.

        Filters to `path_depth <= max_depth`; ORDER BY `path_depth,
        ubo_rut`. Both RUT format variants are checked. Empty list
        if the provider has no UBO rows.
        """
        normalized = normalize_rut(provider_rut)
        dashfree = normalized.replace("-", "")
        sql = """
            SELECT provider_rut,
                   ubo_rut,
                   ubo_name,
                   ubo_type,
                   path_ruts,
                   path_names,
                   path_depth,
                   effective_pct
              FROM ubo_paths
             WHERE provider_rut IN ($1, $2)
               AND path_depth   <= $3
             ORDER BY path_depth, ubo_rut
        """
        # Timer starts BEFORE acquire() so pool-wait latency is
        # included in the histogram. Pool saturation is a real p95
        # contributor; excluding it hides the saturation signal.
        started = time.monotonic()
        try:
            async with self.acquire() as conn:
                rows = await conn.fetch(sql, normalized, dashfree, max_depth)
        finally:
            _observe_query_duration("ubo_paths_real", time.monotonic() - started)
        return [RealOwnershipPath.model_validate(coerce_record(r)) for r in rows]

    async def provider_alerts_real(
        self,
        provider_rut: str,
        *,
        period_year: int | None = None,
        link_types: tuple[str, ...] | None = None,
    ) -> list[RealProviderAlert]:
        """Query real `ministries.provider_alerts` keyed by provider_rut.

        Optional filters:

          * `period_year` — inclusive equality on `period_year`.
          * `link_types`  — IN-list over `link_type` (typical values
            are ``family`` / ``employee`` / ``ownership``).

        ORDER BY `effective_pct DESC NULLS LAST, linked_person_rut` —
        non-null rows sort highest-pct first, then alphabetically by
        linked person; NULL effective_pct rows trail and are
        sub-ordered by linked_person_rut.

        Storage convention: upstream ``provider_alerts`` stores RUTs as
        DASHED (``79690660-K``) or DASH-FREE (``79690660K``), never dotted.
        The query matches both spellings via ``IN ($1, $2)`` but a dotted
        variant (``79.690.660-K``) would not resolve. If a future upstream
        loader ever emits dotted RUTs, update the normalisation here and in
        the sibling methods.
        """
        normalized = normalize_rut(provider_rut)
        dashfree = normalized.replace("-", "")
        sql = """
            SELECT provider_rut,
                   provider_name,
                   period_year,
                   total_amount_clp,
                   total_orders,
                   linked_person_rut,
                   linked_person_name,
                   link_type,
                   ownership_depth,
                   effective_pct,
                   employee_id
              FROM provider_alerts
             WHERE provider_rut IN ($1, $2)
        """
        args: list[Any] = [normalized, dashfree]
        if period_year is not None:
            args.append(period_year)
            sql += f" AND period_year = ${len(args)}"
        if link_types:
            args.append(list(link_types))
            sql += f" AND link_type = ANY(${len(args)}::text[])"
        sql += " ORDER BY effective_pct DESC NULLS LAST, linked_person_rut"
        # Include pool-wait latency.
        started = time.monotonic()
        try:
            async with self.acquire() as conn:
                rows = await conn.fetch(sql, *args)
        finally:
            _observe_query_duration("provider_alerts_real", time.monotonic() - started)
        return [RealProviderAlert.model_validate(coerce_record(r)) for r in rows]

    # ------------------------------------------------------------------
    # ministries.providers — top-N feed + supplier_code bridge.
    #
    # ``providers`` is the pre-aggregated year-level spend table produced
    # by the upstream loader. It is the canonical source for:
    #
    #   1. Top-N by spend for a given fiscal year — this is what the
    #      pipeline iterates over in the seed stage.
    #   2. The ``rut`` <-> ``supplier_code`` bridge. Real
    #      ``chilecompra.purchase_orders`` is keyed by ``supplier_code``
    #      and has no ``supplier_rut`` column at all, so a RUT-driven
    #      order query is impossible without this resolver.
    #
    # Both methods are pure SELECT and parameterised. RUT inputs
    # flow through ``normalize_rut`` and the WHERE clause unions the
    # dashed and dash-free spellings — upstream stores dash-free
    # (``79690660K``) but a caller may still pass the dashed form.
    # ------------------------------------------------------------------

    async def list_providers_real(
        self,
        *,
        period_year: int,
        top_n: int,
        exclude_synthetic: bool = True,
    ) -> list[RealProvider]:
        """Top-N providers by ``total_amount_clp`` for the fiscal year.

        ``exclude_synthetic=True`` (default) filters out rows flagged
        ``is_synthetic_rut=TRUE`` — those are placeholder entries from
        the upstream loader where the RUT could not be verified.
        Real audit runs want verified RUTs only; tests that need to
        exercise synthetic rows opt in with ``exclude_synthetic=False``.

        Ordering is ``total_amount_clp DESC NULLS LAST`` so the top-N
        slice is deterministic and, when spend is tied, stable enough
        for LLM-prompt determinism.
        """
        sql = """
            SELECT rut,
                   supplier_code,
                   name,
                   period_year,
                   total_amount_clp,
                   total_orders,
                   avg_order_amount_clp,
                   is_synthetic_rut
              FROM providers
             WHERE period_year = $1
        """
        args: list[Any] = [period_year]
        if exclude_synthetic:
            sql += " AND is_synthetic_rut = FALSE"
        sql += " ORDER BY total_amount_clp DESC NULLS LAST LIMIT $2"
        args.append(top_n)
        # Timer starts BEFORE acquire() (include pool-wait latency).
        started = time.monotonic()
        try:
            async with self.acquire() as conn:
                rows = await conn.fetch(sql, *args)
        finally:
            _observe_query_duration("list_providers_real", time.monotonic() - started)
        return [RealProvider.model_validate(coerce_record(r)) for r in rows]

    async def resolve_supplier_code(
        self,
        provider_rut: str,
        *,
        period_year: int,
    ) -> str | None:
        """Return the ``supplier_code`` for ``provider_rut`` in ``period_year``.

        The bridge query: given a RUT (any presentation form), find the
        ``chilecompra`` internal supplier ID so downstream order queries
        can proceed. Returns ``None`` when the RUT is unknown for the
        requested year — callers treat ``None`` as "no orders to audit"
        rather than an error.

        Tie-breaking: if a single RUT has multiple rows in the same year
        (upstream does happen to emit these occasionally — different
        ``rut_source`` codes can produce duplicate aggregates), the row
        with the highest ``total_amount_clp`` wins. Matching the top-N
        ordering keeps semantics consistent across methods.
        """
        normalized = normalize_rut(provider_rut)
        dashfree = normalized.replace("-", "")
        sql = """
            SELECT supplier_code
              FROM providers
             WHERE rut IN ($1, $2)
               AND period_year = $3
               AND supplier_code IS NOT NULL
             ORDER BY total_amount_clp DESC NULLS LAST
             LIMIT 1
        """
        # Timer starts BEFORE acquire() (include pool-wait latency).
        started = time.monotonic()
        try:
            async with self.acquire() as conn:
                row = await conn.fetchrow(sql, normalized, dashfree, period_year)
        finally:
            _observe_query_duration("resolve_supplier_code", time.monotonic() - started)
        if row is None:
            return None
        code = row["supplier_code"]
        return str(code) if code is not None else None
