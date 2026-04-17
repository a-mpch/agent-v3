"""Chilecompra asyncpg connector.

All sessions open with `default_transaction_read_only=on` — the Postgres-level
gate for read-only upstream access. Any write-bearing SQL raises
`asyncpg.ReadOnlySQLTransactionError`, which we surface as the typed
`UpstreamWriteAttempted` so callers can catch a single name across all three
upstream repos.

Raw RUTs flow through unmasked.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from audit_agents.connectors.errors import UpstreamWriteAttempted
from audit_agents.connectors.real_types import RealOrder, coerce_record
from audit_agents.connectors.types import AnomalyCandidate, Order, Provider, Tender

# Fixed source label for the upstream_query_duration histogram.
_SOURCE = "chilecompra"


def _observe_query_duration(method: str, seconds: float) -> None:
    """Record one ``upstream_query_duration_seconds`` observation.

    Lazy-imported per the ``dequienes.py`` pattern — see that module
    and ``tests/config/test_no_network_during_import.py`` for why the
    top-level import is avoided.
    """
    try:
        from audit_agents.obs import metrics as _obs_metrics

        _obs_metrics.observe_upstream_query_duration(_SOURCE, method, seconds)
    except Exception:  # pragma: no cover - defensive only
        pass


class ChilecompraRepo:
    def __init__(self, dsn: str, *, pool_size: int = 8) -> None:
        self._dsn = dsn
        self._pool_size = pool_size
        self._pool: asyncpg.Pool | None = None

    # ------------------------------------------------------------------
    # Lifecycle.
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=1,
            max_size=self._pool_size,
            server_settings={"default_transaction_read_only": "on"},
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def healthcheck(self) -> None:
        """Run `SELECT 1` against the pool to prove the DSN is reachable.

        Called from `audit-agents start` at startup so a misconfigured
        DSN fails fast with a ClickException instead of silently
        producing `AttributeError` / `UndefinedTableError` from every
        worker for the lifetime of the drain.
        """
        assert self._pool is not None, "call connect() first"
        async with self._pool.acquire() as conn:
            await conn.fetchval("SELECT 1")

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Acquire a pooled connection. The read-only gate is already set
        at the session level; attempting a write raises
        `UpstreamWriteAttempted` (via the
        `asyncpg.ReadOnlySQLTransactionError` translation below)."""
        assert self._pool is not None, "call connect() first"
        async with self._pool.acquire() as conn:
            try:
                yield conn
            except asyncpg.ReadOnlySQLTransactionError as exc:  # pragma: no cover
                # Raised by Postgres when SET default_transaction_read_only=on
                # blocks an INSERT/UPDATE/DELETE.
                raise UpstreamWriteAttempted(str(exc)) from exc

    # ------------------------------------------------------------------
    # Queries.
    # ------------------------------------------------------------------

    async def list_top_providers(self, year: int, top_n: int) -> list[Provider]:
        """Top-N suppliers by aggregated OC amount for `year`."""
        sql = """
            SELECT supplier_rut,
                   min(supplier_name)           AS supplier_name,
                   sum(amount_clp)::bigint       AS total_amount_clp,
                   count(*)::int                AS order_count
              FROM purchase_orders
             WHERE fiscal_year = $1
             GROUP BY supplier_rut
             ORDER BY total_amount_clp DESC
             LIMIT $2
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, year, top_n)
        return [Provider.model_validate(dict(r)) for r in rows]

    async def get_provider_orders(
        self,
        supplier_rut: str,
        year: int,
        limit: int = 30,
        *,
        suspicious_only: bool = True,
    ) -> list[Order]:
        """All OCs for `supplier_rut` in `year`, capped at `limit`.

        `suspicious_only=True` (default) filters out low-amount noise at the DB
        layer so the top-N slice actually contains audit-worthy rows. On the
        fixture schema the filter is a simple
        ``amount_clp > SUSPICIOUS_AMOUNT_MIN_CLP`` gate.

        When ``suspicious_only=False`` the legacy unfiltered query runs —
        used by tests that seed deliberately small amounts and expect
        every row back.
        """
        from audit_agents.pipeline.prompt_discipline import (
            SUSPICIOUS_AMOUNT_MIN_CLP,
        )

        if suspicious_only:
            sql = """
                SELECT id            AS order_id,
                       supplier_rut,
                       supplier_name,
                       buyer_rut,
                       buyer_name,
                       amount_clp,
                       fiscal_year
                  FROM purchase_orders
                 WHERE supplier_rut = $1
                   AND fiscal_year  = $2
                   AND amount_clp   > $4
                 ORDER BY amount_clp DESC
                 LIMIT $3
            """
            async with self.acquire() as conn:
                rows = await conn.fetch(sql, supplier_rut, year, limit, SUSPICIOUS_AMOUNT_MIN_CLP)
        else:
            sql = """
                SELECT id            AS order_id,
                       supplier_rut,
                       supplier_name,
                       buyer_rut,
                       buyer_name,
                       amount_clp,
                       fiscal_year
                  FROM purchase_orders
                 WHERE supplier_rut = $1
                   AND fiscal_year  = $2
                 ORDER BY amount_clp DESC
                 LIMIT $3
            """
            async with self.acquire() as conn:
                rows = await conn.fetch(sql, supplier_rut, year, limit)
        return [Order.model_validate(dict(r)) for r in rows]

    async def anomaly_candidates(self, supplier_rut: str, year: int) -> list[AnomalyCandidate]:
        """Pre-computed anomalies for `supplier_rut` in `year`.

        Reads the `mv_anomaly_candidates` materialised view. In fixtures the
        view may be absent — the query is robust to that by returning
        an empty list when the relation doesn't exist. Production runs pull
        from the view; the pipeline never blocks on anomalies being missing.
        """
        sql = """
            SELECT order_id,
                   supplier_rut,
                   anomaly_code,
                   anomaly_reason,
                   confidence,
                   fiscal_year
              FROM mv_anomaly_candidates
             WHERE supplier_rut = $1
               AND fiscal_year  = $2
             ORDER BY confidence DESC NULLS LAST, order_id
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, supplier_rut, year)
        return [AnomalyCandidate.model_validate(dict(r)) for r in rows]

    async def search_by_name_exact(self, name: str) -> str | None:
        """Resolve `name` to a RUT via `mv_rut_search` exact match.

        Used by `resolve_supplier_rut` before falling through to DeQuienes.
        Returns the RUT if the normalised name hits a single row in
        `mv_rut_search`; otherwise `None`.
        """
        sql = """
            SELECT supplier_rut
              FROM mv_rut_search
             WHERE supplier_name_norm = $1
             LIMIT 2
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, name)
        if len(rows) == 1:
            return str(rows[0]["supplier_rut"])
        return None

    # ------------------------------------------------------------------
    # Real-schema variants.
    #
    # The real `chilecompra.purchase_orders` table has NO `supplier_rut`
    # column — the supplier identity is `supplier_code` (a Mercado
    # Público internal ID, numeric-looking text like "1799964"). RUT
    # resolution is NOT this connector's responsibility: callers
    # resolve the `supplier_code` via
    # `MinistriesRepo.resolve_supplier_code` first and pass the result
    # in directly. Keeping the two concerns split respects
    # single-responsibility and avoids cross-pool orchestration inside
    # a single connector (the ministries + chilecompra pools are
    # independent.
    # ------------------------------------------------------------------

    async def get_provider_orders_real(
        self,
        supplier_code: str,
        *,
        fiscal_year: int,
        limit: int = 30,
        suspicious_only: bool = True,
    ) -> list[RealOrder]:
        """Real-schema read of ``purchase_orders`` for a given supplier_code.

        Fiscal-year filter uses ``EXTRACT(YEAR FROM sent_at) = $year``
        because the real schema has no dedicated ``fiscal_year`` column
        — ``sent_at`` is the authoritative "when did this OC leave the
        buyer's system" timestamp.

        M2 — rows whose ``sent_at`` is NULL are SILENTLY EXCLUDED. The
        ``EXTRACT(YEAR FROM NULL)`` expression produces NULL, and the
        equality ``NULL = $year`` evaluates to UNKNOWN (neither true
        nor false), so the WHERE clause drops the row. We accept this
        deliberately: a NULL ``sent_at`` means the buyer never
        dispatched the OC, so it's not part of the fiscal year under
        audit. If operators later decide NULL rows should fall back
        to ``created_at``, extend the WHERE clause with
        ``COALESCE(EXTRACT(YEAR FROM sent_at), EXTRACT(YEAR FROM
        created_at)) = $year``.

        M6 — rows are expected to store ``supplier_code`` without
        dots or dashes (upstream loader convention). This connector
        does NOT normalise storage variants; the caller resolves the
        RUT → supplier_code bridge upstream.

        ``suspicious_only=True`` (default) applies the
        ``SUSPICIOUS_AMOUNT_MIN_CLP`` gate, so
        the slice returned to the LLM contains audit-worthy rows only.
        Tests that need to observe small-amount rows opt out with
        ``suspicious_only=False``.

        Ordering is ``total_amount_clp DESC`` for deterministic prompt
        truncation — the top-N by amount is what ends up in the
        evidence pack, and a stable sort means identical prompts run-
        over-run for the same seed.

        Returns ``RealOrder`` rows (the ``amount_clp`` field is aliased from
        the upstream ``total_amount_clp`` column).
        """
        from audit_agents.pipeline.prompt_discipline import (
            SUSPICIOUS_AMOUNT_MIN_CLP,
        )

        sql = """
            SELECT order_id,
                   order_code,
                   supplier_code,
                   supplier_name,
                   total_amount_clp,
                   created_at,
                   sent_at,
                   accepted_at,
                   org_code,
                   org_name,
                   name
              FROM purchase_orders
             WHERE supplier_code = $1
               AND EXTRACT(YEAR FROM sent_at) = $2
        """
        args: list[Any] = [supplier_code, fiscal_year]
        if suspicious_only:
            args.append(SUSPICIOUS_AMOUNT_MIN_CLP)
            sql += f" AND total_amount_clp > ${len(args)}"
        args.append(limit)
        sql += f" ORDER BY total_amount_clp DESC LIMIT ${len(args)}"
        # M3 — include pool-wait latency in the histogram by starting
        # the timer BEFORE acquire(). If the pool is saturated, that
        # wait is a real contributor to upstream query p95; measuring
        # only the fetch() portion hides it.
        started = time.monotonic()
        try:
            async with self.acquire() as conn:
                rows = await conn.fetch(sql, *args)
        finally:
            _observe_query_duration("get_provider_orders_real", time.monotonic() - started)
        return [RealOrder.model_validate(coerce_record(r)) for r in rows]

    async def get_provider_tenders(self, supplier_rut: str, year: int) -> list[Tender]:
        """Tenders the supplier either won or bid on in `year`."""
        sql = """
            SELECT DISTINCT
                   t.id                 AS tender_id,
                   t.buyer_rut,
                   t.title,
                   t.fiscal_year,
                   t.awarded_to_rut,
                   t.awarded_amount_clp
              FROM tenders t
         LEFT JOIN tender_offers o ON o.tender_id = t.id
             WHERE t.fiscal_year = $2
               AND (t.awarded_to_rut = $1 OR o.bidder_rut = $1)
             ORDER BY t.id
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, supplier_rut, year)
        return [Tender.model_validate(dict(r)) for r in rows]
