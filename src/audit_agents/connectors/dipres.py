"""DIPRES asyncpg connector.

Read-only session enforcement lives at the Postgres layer.

Fixture-mode methods:

- `get_transfers_by_counterpart(rut, year)` — all four cartera shards
  (`compromisos`, `devengos`, `contable`, `bancaria`) filtered by the
  counterpart RUT and fiscal year. The production schema shards these
  into separate tables; the fixture collapses them into a single
  `cartera` with a `cartera_source` discriminator column so the same
  SQL expresses the MVP shape.
- `get_transfer_mismatches(purchase_order_ids, year)` — the raw
  cartera rows that carry one of the supplier's purchase-order ids.
  Returns EVERY such transfer (with its counterpart_rut attached); the
  allow-list filter is applied downstream by the DIPRES agent tool using
  a separate `AliasRepo` pool against the app DB.

Real-schema methods:

- `get_transfers_by_counterpart_real(counterpart_rut, *, fiscal_year,
  limit)` — reads ``audit_2026.fact_og1_transfers``. The real table
  HAS a counterpart column (``receiving_entity_rut``, probe-confirmed
  2026-04-17); the query filters on it using ``IN ($dashed,
  $dashfree)`` so either RUT storage format resolves.
- `get_procurement_by_supplier_real(supplier_rut, *, supplier_name,
  fiscal_year, limit)` — reads ``audit_2026.fact_og2_procurement``.
  The real table has NO RUT column; the query falls back to a
  case-insensitive substring match on ``payment_recipient_name`` (the
  one supplier-identifying column the probe found). The
  ``supplier_rut`` parameter is validated/normalised for API symmetry
  with OG1 but does not appear in the WHERE clause.

PgBouncer transaction-mode compatibility.

Production DIPRES sits behind PgBouncer in transaction-mode pooling.
Transaction-mode rejects session-level ``SET
default_transaction_read_only = on`` because the setting would apply
to the wrong backend connection once PgBouncer reshuffles the pool.

Use the read-only GUC via the DSN ``options`` startup flag
(``?options=-c default_transaction_read_only=on``). PgBouncer
propagates startup options to the backend connection at startup, so
the GUC is set once per connection and respected for every query
regardless of pool mode. ``asyncpg`` doesn't URL-decode the options
string, so we pass the raw ``-c key=value`` form via the ``options``
kwarg equivalent on the DSN.

If a future PgBouncer config ever strips the options flag, the
connector still enforces read-only at the per-query level through
``acquire()`` — every acquired connection is wrapped in an implicit
``BEGIN TRANSACTION READ ONLY`` via
``conn.transaction(readonly=True)``. This fallback is proven in
``tests/connectors/test_dipres_pgbouncer.py``.

``get_transfer_mismatches`` owns only the DIPRES half of the data. The two
cross-container joins are done by the tool layer with its own pools
(``AliasRepo`` for the app DB, ``ChilecompraRepo`` for the chilecompra
container).
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from urllib.parse import ParseResult, parse_qsl, urlencode, urlparse, urlunparse

import asyncpg

from audit_agents.connectors.errors import UpstreamWriteAttempted
from audit_agents.connectors.real_types import (
    RealProcurement,
    RealTransfer,
    coerce_record,
)
from audit_agents.connectors.types import Transfer, TransferMismatchRow
from audit_agents.guards import normalize_rut

# Fixed source label for the upstream_query_duration histogram.
_SOURCE = "dipres"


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


# DSN options fragment that PgBouncer propagates as a startup packet.
# ``-c`` sets a GUC at connection time; the name matches the server-
# side setting.
_READ_ONLY_OPTIONS = "-c default_transaction_read_only=on"


def _dsn_with_read_only_options(dsn: str) -> str:
    """Return ``dsn`` with the read-only startup option merged into ``options=``.

    asyncpg parses its DSN with ``parse_qs(strict_parsing=True)`` which
    silently keeps only the LAST duplicate-key value. Merge into a single
    ``options=`` value so caller-supplied options are preserved. The existing
    fragment and our ``-c default_transaction_read_only=on`` GUC join with a
    single space (libpq's own concatenation convention for ``-c`` flags).

    Idempotent: applying it twice is a no-op (the check uses the raw
    GUC name, which is present after the first application).
    """
    parsed = urlparse(dsn)
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    existing_options: str | None = None
    other_pairs: list[tuple[str, str]] = []
    for key, value in query_pairs:
        if key == "options":
            # parse_qsl preserves ALL duplicate-key pairs, unlike
            # parse_qs(strict_parsing=True). We fold them with a single
            # space so the end result is the same as if the caller had
            # written one ``options=`` to start with.
            existing_options = f"{existing_options} {value}" if existing_options else value
        else:
            other_pairs.append((key, value))
    if existing_options is not None and "default_transaction_read_only" in existing_options:
        # Idempotency: already applied, nothing to do. Rebuild the DSN
        # from the normalised pairs so repeat calls produce an identical
        # string (no spurious leading ``&`` or re-ordering).
        return _rebuild_dsn(parsed, other_pairs, existing_options)
    merged = f"{existing_options} {_READ_ONLY_OPTIONS}" if existing_options else _READ_ONLY_OPTIONS
    return _rebuild_dsn(parsed, other_pairs, merged)


def _rebuild_dsn(
    parsed: ParseResult,
    other_pairs: list[tuple[str, str]],
    options_value: str,
) -> str:
    """Splice ``options_value`` into ``parsed``'s query string.

    Helper isolated so both the idempotent short-circuit and the merge
    path produce an identical output DSN — important so a repeat call
    to :func:`_dsn_with_read_only_options` returns the exact same string
    byte-for-byte.
    """
    # ``options`` always appears last — matches the pre-fix layout and
    # keeps diffs on existing test snapshots stable.
    final_pairs = [*other_pairs, ("options", options_value)]
    new_query = urlencode(final_pairs)
    return urlunparse(parsed._replace(query=new_query))


class DipresRepo:
    def __init__(self, dsn: str, *, pool_size: int = 4) -> None:
        self._dsn = dsn
        self._pool_size = pool_size
        self._pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        """Build the pool. Read-only enforcement lives in ``acquire()``.

        Earlier revisions wrapped the DSN with a ``?options=-c
        default_transaction_read_only=on`` startup flag so the GUC
        would survive PgBouncer transaction-mode pool reshuffles.
        Some PgBouncer deployments reject that specific option as an
        unsupported startup parameter (``ProtocolViolationError``), so
        pool creation itself fails. The defence-in-depth layer now
        sits entirely in :meth:`acquire`, which wraps every acquired
        connection in ``conn.transaction(readonly=True)`` — that works
        regardless of PgBouncer mode and is proven by
        ``test_acquire_rejects_writes_even_without_dsn_options``.

        If a future deploy sits behind a PgBouncer that DOES accept
        the options flag, we can re-enable ``_dsn_with_read_only_options``
        here as an additional defence, but it's no longer load-bearing.
        """
        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=1,
            max_size=self._pool_size,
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
        """Wrap every connection in ``conn.transaction(readonly=True)``.

        Every query issued through an acquired connection runs inside an
        explicit ``BEGIN TRANSACTION READ ONLY`` / ``COMMIT`` pair. Writes raise
        :class:`asyncpg.ReadOnlySQLTransactionError`, which we translate
        to the typed :class:`UpstreamWriteAttempted` so callers can
        catch one name across every upstream repo.

        Slightly chattier (BEGIN/COMMIT per acquire) but the latency
        overhead is well below the p95 envelope for audit_2026 reads
        and the read-only guarantee is worth the cost.
        """
        assert self._pool is not None, "call connect() first"
        async with self._pool.acquire() as conn:
            try:
                async with conn.transaction(readonly=True):
                    yield conn
            except asyncpg.ReadOnlySQLTransactionError as exc:
                raise UpstreamWriteAttempted(str(exc)) from exc

    # ------------------------------------------------------------------
    # Fixture-mode queries.
    # ------------------------------------------------------------------

    async def get_transfers_by_counterpart(self, rut: str, year: int) -> list[Transfer]:
        """All cartera rows where `rut` is the counterpart in `year`."""
        sql = """
            SELECT document_id,
                   purchase_order_id,
                   counterpart_rut,
                   amount_clp,
                   transfer_date::text AS transfer_date,
                   cartera_source,
                   fiscal_year
              FROM cartera
             WHERE counterpart_rut = $1
               AND fiscal_year     = $2
             ORDER BY transfer_date, document_id
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, rut, year)
        return [Transfer.model_validate(dict(r)) for r in rows]

    async def get_transfer_mismatches(
        self,
        purchase_order_ids: Sequence[str],
        year: int,
        *,
        supplier_rut: str,
    ) -> list[TransferMismatchRow]:
        """Raw cartera rows for the supplier's purchase-order ids.

        This query runs against the DIPRES DSN **only** — no join onto
        `purchase_orders` or `dipres_supplier_aliases`, because those
        tables live in other containers in production. The DIPRES
        tool wrapper assembles the cross-DB view with its own pools:

          1. Chilecompra → list of OC ids for the supplier (via
             `ChilecompraRepo.get_provider_orders` or equivalent).
          2. DIPRES → this method, returning every transfer on those
             OC ids.
          3. App DB → `AliasRepo.is_allowed_alias` (or
             `allowed_counterparts`) to drop rows whose counterpart
             is whitelisted.

        The returned `TransferMismatchRow` records are RAW — they
        haven't yet been filtered against the allow-list. Callers
        MUST apply the allow-list filter (plus the self-RUT
        exemption) before presenting them as mismatches. A defensive
        caller can treat the absence of the filter as a
        failed-closed default (show all transfers as mismatches).

        `supplier_rut` is needed as the `expected_counterpart_rut`
        value on the returned rows — there is no `purchase_orders`
        join to infer it from on the DIPRES side.
        """
        if not purchase_order_ids:
            return []
        sql = """
            SELECT c.document_id,
                   $3::text            AS expected_counterpart_rut,
                   c.counterpart_rut   AS actual_counterpart_rut,
                   c.amount_clp,
                   c.transfer_date::text AS transfer_date
              FROM cartera c
             WHERE c.purchase_order_id = ANY($1::text[])
               AND c.fiscal_year       = $2
             ORDER BY c.transfer_date, c.document_id
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, list(purchase_order_ids), year, supplier_rut)
        return [TransferMismatchRow.model_validate(dict(r)) for r in rows]

    # ------------------------------------------------------------------
    # Real-schema queries.
    #
    # Both methods target ``audit_2026.*`` tables as observed in a live
    # environment. The fiscal-year filter uses
    # ``anio = $year::text`` because upstream stores the year as text
    # (the loader preserves the spreadsheet cell format). Results are
    # ORDER BY'd on a deterministic tuple so the top-N slice is stable
    # across runs — prompt determinism depends on this.
    # ------------------------------------------------------------------

    async def get_transfers_by_counterpart_real(
        self,
        counterpart_rut: str,
        *,
        fiscal_year: int,
        limit: int = 30,
    ) -> list[RealTransfer]:
        """Real-schema read of ``fact_og1_transfers`` for a given counterpart.

        Filters on ``receiving_entity_rut`` — the probe-confirmed
        counterpart column on ``audit_2026.fact_og1_transfers``. Both
        the dashed (``79690660-K``) and dash-free (``79690660K``)
        storage formats are matched via ``IN ($1, $2)`` so callers
        don't have to know which spelling the upstream loader chose
        for a given row.

        Fiscal-year filter uses ``anio = $year::text`` because the
        upstream column is TEXT (the spreadsheet loader preserves the
        original cell format). Null-safe: ``anio`` is nullable in the
        real schema; rows with NULL ``anio`` are excluded by the
        equality check, which matches the desired semantics (a row
        without a known year can't be in the queried year).

        Ordering is ``(agreement_signing_date ASC NULLS LAST,
        agreement_id ASC)`` so deterministic truncation under LIMIT
        always surfaces the same top-N for the same inputs.
        """
        normalized = normalize_rut(counterpart_rut)
        dashfree = normalized.replace("-", "")
        sql = """
            SELECT id::text AS id,
                   agreement_id,
                   transfer_name,
                   transfer_purpose,
                   agreement_signing_date,
                   start_date,
                   end_date,
                   validity_days,
                   receiving_entity_rut,
                   receiving_entity_name,
                   total_agreement_amount_clp,
                   total_paid_amount_clp,
                   anio
              FROM audit_2026.fact_og1_transfers
             WHERE receiving_entity_rut IN ($1, $2)
               AND anio = $3
             ORDER BY agreement_signing_date ASC NULLS LAST, agreement_id ASC
             LIMIT $4
        """
        # Cast fiscal_year to text at the Python boundary — upstream
        # stores ``anio`` as TEXT and asyncpg won't auto-coerce int->text
        # through the ``::text`` SQL cast when binding.
        # Timer starts BEFORE acquire() so pool-wait latency is
        # part of the histogram. PgBouncer adds meaningful wait time
        # under load; excluding it hides the saturation signal.
        started = time.monotonic()
        try:
            async with self.acquire() as conn:
                rows = await conn.fetch(sql, normalized, dashfree, str(fiscal_year), limit)
        finally:
            _observe_query_duration(
                "get_transfers_by_counterpart_real",
                time.monotonic() - started,
            )
        return [RealTransfer.model_validate(coerce_record(r)) for r in rows]

    async def get_procurement_by_supplier_real(
        self,
        supplier_rut: str,
        *,
        supplier_name: str,
        fiscal_year: int,
        limit: int = 30,
    ) -> list[RealProcurement]:
        """Real-schema read of ``fact_og2_procurement`` for a given supplier.

        NAME-MATCH FALLBACK. The probe (2026-04-17) confirmed that
        ``audit_2026.fact_og2_procurement`` has NO RUT column — the
        only supplier-identifying field is ``payment_recipient_name``
        (free text, nullable). Until DIPRES upstream adds a
        ``supplier_rut`` column (tracked as a schema-upgrade request),
        this method matches on ``payment_recipient_name ILIKE
        '%' || $name || '%'``.

        ``supplier_rut`` is validated through ``normalize_rut`` for API
        symmetry with OG1 — the method accepts the usual dashed /
        dash-free / dotted presentation forms — but the normalised RUT
        does not appear in the WHERE clause. Callers that want a
        RUT-driven filter must first resolve the RUT to a canonical
        supplier name via ``MinistriesRepo.list_providers_real``.

        Case-insensitive substring match is deliberate: upstream
        loader variants emit name variants (``ACME SA`` / ``acme
        s.a.`` / ``ACME S.A.``) and the stronger exact match would
        silently drop real matches.

        Ordering is ``(award_date ASC NULLS LAST, purchase_id ASC)``
        for deterministic LIMIT behaviour.
        """
        # Normalise for API symmetry — raise InvalidRut on malformed
        # input rather than silently masking it. Result isn't spliced
        # into SQL (there's no RUT column), but the validation is the
        # caller-visible contract.
        normalize_rut(supplier_rut)
        sql = """
            SELECT id::text AS id,
                   purchase_id,
                   purchase_modality,
                   acquisition_name,
                   contracted_product_service,
                   purchase_purpose,
                   award_resolution_number,
                   award_resolution_date,
                   purchase_order_count,
                   total_paid_amount,
                   total_amount_clp,
                   total_paid_amount_clp,
                   award_date,
                   service_start_date,
                   service_end_date,
                   payment_recipient_name,
                   anio
              FROM audit_2026.fact_og2_procurement
             WHERE payment_recipient_name ILIKE '%' || $1 || '%'
               AND anio = $2
             ORDER BY award_date ASC NULLS LAST, purchase_id ASC
             LIMIT $3
        """
        # Cast fiscal_year to text at the Python boundary — upstream
        # stores ``anio`` as TEXT (see OG1 note above).
        # Timer starts BEFORE acquire() (include pool-wait latency).
        started = time.monotonic()
        try:
            async with self.acquire() as conn:
                rows = await conn.fetch(sql, supplier_name, str(fiscal_year), limit)
        finally:
            _observe_query_duration(
                "get_procurement_by_supplier_real",
                time.monotonic() - started,
            )
        return [RealProcurement.model_validate(coerce_record(r)) for r in rows]
