"""Mode-aware dispatch over fixture vs real connector methods.

Centralises the ``settings.audit_agents_mode`` branch in one place so
CLI + pipeline callers don't each need to check the mode. The facade is
a small class with method signatures shaped like the existing fixture
methods; it forwards to the matching real variant when ``mode='real'``.

Design notes
------------
* The underlying connector CLASSES stay as they were (fixture and real
  methods live side-by-side on the same class). This avoids a breaking rename.
* Return types are `Union[fixture_type, real_type]` because the pipeline
  layer (``_build_<stage>_prompt`` + ``truncate_to_budget``) treats
  row objects via duck-typing on the shared fields (``supplier_rut`` /
  ``amount_clp`` / ...). Callers that need strict typing discriminate on
  ``facade.mode``.
* ``get_provider_orders`` in real mode bridges through
  ``MinistriesRepo.resolve_supplier_code`` — the real
  ``chilecompra.purchase_orders`` table has no RUT column, only a
  ``supplier_code``. Unresolved RUTs yield an empty list (no orders to
  audit) rather than an error.
* ``family_conflicts`` in real mode hardcodes the
  ``("family", "employee")`` link-type filter — those are the two edge
  kinds we audit. Ownership edges ride through ``ubo_paths`` instead.
* ``transfer_mismatches`` in real mode has no direct equivalent; we
  surface ``get_procurement_by_supplier_real`` as a proxy (supplier name
  match). The stage
  layer treats an empty result as "no data".
* ``get_provider_tenders`` / ``anomaly_candidates`` / ``search_by_name_exact``
  have no real-schema equivalent today (the fixture MVs / tables
  are absent upstream). Real-mode callers get an empty result rather
  than an exception so the LLM tool loop doesn't stall; the pipeline
  treats empty the same way it treats "nothing to audit".
"""

from __future__ import annotations

import logging
from typing import Literal

from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.dipres import DipresRepo
from audit_agents.connectors.ministries import MinistriesRepo
from audit_agents.connectors.real_types import (
    RealOrder,
    RealOwnershipPath,
    RealProcurement,
    RealProvider,
    RealProviderAlert,
    RealTransfer,
)
from audit_agents.connectors.types import (
    AnomalyCandidate,
    FamilyConflictRow,
    Order,
    OwnershipPath,
    Provider,
    Tender,
    Transfer,
    TransferMismatchRow,
)

logger = logging.getLogger(__name__)

Mode = Literal["fixture", "real"]


def _escape_ilike_wildcards(name: str) -> str:
    """Escape ``%``, ``_``, and ``\\`` so ILIKE treats them as literals.

    The real-mode ``transfer_mismatches`` path substrings the name
    into an ``ILIKE '%' || $name || '%'`` pattern. Any wildcard meta-
    character in the name would otherwise widen the match beyond its
    literal intent (an ``_`` matches any single character, a ``%``
    matches any substring, and a caller-supplied trailing backslash
    could escape our own bracketing wildcards).

    Postgres defaults the escape character to backslash; our SQL uses
    the default so doubling the backslash in the search term is
    sufficient.

    Order matters: escape backslash FIRST so we don't double-escape the
    backslashes inserted in front of ``%`` / ``_`` afterwards.
    """
    return name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class ConnectorFacade:
    """Mode-aware dispatch. Instantiated once per CLI invocation / worker.

    ``mode`` is the only runtime switch the facade cares about; the
    three underlying connectors are used for their fixture OR real
    methods depending on mode.
    """

    __slots__ = ("_chilecompra", "_dipres", "_ministries", "_mode")

    def __init__(
        self,
        *,
        chilecompra: ChilecompraRepo,
        ministries: MinistriesRepo,
        dipres: DipresRepo,
        mode: Mode,
    ) -> None:
        self._chilecompra = chilecompra
        self._ministries = ministries
        self._dipres = dipres
        self._mode: Mode = mode

    @property
    def mode(self) -> Mode:
        return self._mode

    # ------------------------------------------------------------------
    # Top-N providers — seed feed for ``audit-agents enqueue``.
    # ------------------------------------------------------------------

    async def list_top_providers(
        self, *, year: int, top_n: int
    ) -> list[Provider] | list[RealProvider]:
        if self._mode == "real":
            return await self._ministries.list_providers_real(period_year=year, top_n=top_n)
        return await self._chilecompra.list_top_providers(year=year, top_n=top_n)

    # ------------------------------------------------------------------
    # Orders — fixture is RUT-keyed; real bridges RUT → supplier_code.
    # ------------------------------------------------------------------

    async def get_provider_orders(
        self,
        supplier_rut: str,
        *,
        fiscal_year: int,
        limit: int = 30,
        suspicious_only: bool = True,
    ) -> list[Order] | list[RealOrder]:
        if self._mode == "real":
            supplier_code = await self._ministries.resolve_supplier_code(
                supplier_rut, period_year=fiscal_year
            )
            if supplier_code is None:
                # Log the unresolved RUT with structured context so operators
                # can distinguish "RUT unknown upstream" from
                # "supplier had no activity in this year" when grepping
                # logs. We intentionally do NOT raise — the pipeline
                # treats empty-orders as "no signal on the orders
                # stage" and keeps moving to UBO / DIPRES.
                logger.warning(
                    "facade.get_provider_orders: supplier_code unresolved",
                    extra={
                        "supplier_rut": supplier_rut,
                        "period_year": fiscal_year,
                        "mode": "real",
                    },
                )
                return []
            return await self._chilecompra.get_provider_orders_real(
                supplier_code,
                fiscal_year=fiscal_year,
                limit=limit,
                suspicious_only=suspicious_only,
            )
        return await self._chilecompra.get_provider_orders(
            supplier_rut=supplier_rut,
            year=fiscal_year,
            limit=limit,
            suspicious_only=suspicious_only,
        )

    # ------------------------------------------------------------------
    # UBO ownership paths.
    # ------------------------------------------------------------------

    async def ubo_paths(
        self, supplier_rut: str, *, max_depth: int = 5
    ) -> list[OwnershipPath] | list[RealOwnershipPath]:
        if self._mode == "real":
            return await self._ministries.ubo_paths_real(
                provider_rut=supplier_rut, max_depth=max_depth
            )
        return await self._ministries.ubo_paths_lookup(rut=supplier_rut, max_hops=max_depth)

    # ------------------------------------------------------------------
    # Family / employee conflicts.
    # ------------------------------------------------------------------

    async def family_conflicts(
        self,
        supplier_rut: str,
        *,
        period_year: int | None = None,
    ) -> list[FamilyConflictRow] | list[RealProviderAlert]:
        if self._mode == "real":
            # Real ``provider_alerts`` carries three link_type values:
            # ``family`` / ``employee`` / ``ownership``. Ownership edges
            # are covered by ``ubo_paths`` (effective_pct-aware), so the
            # conflict surface here keeps to family + employee.
            return await self._ministries.provider_alerts_real(
                provider_rut=supplier_rut,
                period_year=period_year,
                link_types=("family", "employee"),
            )
        return await self._ministries.list_family_conflicts(rut=supplier_rut)

    # ------------------------------------------------------------------
    # DIPRES transfers by counterpart.
    # ------------------------------------------------------------------

    async def transfers_by_counterpart(
        self,
        counterpart_rut: str,
        *,
        fiscal_year: int,
        limit: int = 30,
    ) -> list[Transfer] | list[RealTransfer]:
        if self._mode == "real":
            return await self._dipres.get_transfers_by_counterpart_real(
                counterpart_rut=counterpart_rut,
                fiscal_year=fiscal_year,
                limit=limit,
            )
        return await self._dipres.get_transfers_by_counterpart(
            rut=counterpart_rut, year=fiscal_year
        )

    # ------------------------------------------------------------------
    # DIPRES procurement / transfer mismatch cross-reference.
    # ------------------------------------------------------------------

    async def transfer_mismatches(
        self,
        supplier_rut: str,
        *,
        fiscal_year: int,
        supplier_name: str = "",
        purchase_order_ids: list[str] | None = None,
    ) -> list[TransferMismatchRow] | list[RealProcurement]:
        """Fixture path mirrors the existing mismatch query; real path
        returns procurement rows keyed by supplier name.

        Real ``audit_2026.fact_og2_procurement`` has no RUT column, so
        the real-mode branch relies on ``supplier_name`` to match
        ``payment_recipient_name``. Callers that only have a RUT pass
        ``supplier_name=""`` and the stage layer treats an empty result
        as "no mismatch data" rather than "clean".

        An empty ``supplier_name`` in real mode short-circuits to
        ``[]``. Pre-fix the empty name produced ``ILIKE '%%'`` which
        matched every row in the table; the LLM then reasoned over 30
        unrelated procurement rows and produced nonsense findings.
        Wildcard metacharacters in the name are escaped before the
        query so a pathological name can't fan out beyond its literal
        substring match.
        """
        if self._mode == "real":
            if not supplier_name:
                return []
            escaped_name = _escape_ilike_wildcards(supplier_name)
            return await self._dipres.get_procurement_by_supplier_real(
                supplier_rut=supplier_rut,
                supplier_name=escaped_name,
                fiscal_year=fiscal_year,
            )
        return await self._dipres.get_transfer_mismatches(
            purchase_order_ids or [],
            fiscal_year,
            supplier_rut=supplier_rut,
        )

    # ------------------------------------------------------------------
    # Tool-level upstream reads that bypassed the facade in earlier revisions.
    # Each of these maps to a fixture-only code path; real mode
    # returns an empty result rather than raising so the LLM tool loop
    # does not stall. The stage layer already treats empty-list from
    # these reads as "no signal" — identical to the mode-A / mode-B
    # "empty table" case.
    # ------------------------------------------------------------------

    async def get_provider_tenders(
        self,
        supplier_rut: str,
        *,
        year: int,
    ) -> list[Tender]:
        """Tenders the supplier won or bid on in ``year``.

        Fixture path reads the ``tenders`` + ``tender_offers`` join. No
        real-schema equivalent exists: real Chilecompra hasn't
        loaded tenders into the same container, so we return ``[]``
        deliberately rather than hitting a non-existent table.
        """
        if self._mode == "real":
            return []
        return await self._chilecompra.get_provider_tenders(supplier_rut=supplier_rut, year=year)

    async def anomaly_candidates(
        self,
        supplier_rut: str,
        *,
        year: int,
    ) -> list[AnomalyCandidate]:
        """Pre-computed anomaly candidates from ``mv_anomaly_candidates``.

        Fixture path reads the materialised view. Real mode has no such
        MV upstream; return an empty list instead of raising so the
        tool loop keeps moving. Callers treat empty as "no pre-computed
        anomalies" (identical to the fixture case where the MV exists
        but contains no rows for this supplier).
        """
        if self._mode == "real":
            return []
        return await self._chilecompra.anomaly_candidates(supplier_rut=supplier_rut, year=year)

    async def search_by_name_exact(self, name: str) -> str | None:
        """Resolve a supplier name to a RUT via ``mv_rut_search`` exact match.

        Fixture-only path. Real mode has no equivalent MV yet; return
        ``None`` so the caller (``resolve_supplier_rut`` tool) falls
        through to the DeQuienes waterfall without raising.
        """
        if self._mode == "real":
            return None
        return await self._chilecompra.search_by_name_exact(name)

    async def transfer_mismatches_raw(
        self,
        purchase_order_ids: list[str],
        *,
        fiscal_year: int,
        supplier_rut: str,
    ) -> list[TransferMismatchRow]:
        """Cartera rows keyed by the supplier's OC ids (fixture only).

        Used by the DIPRES tool wrapper to assemble the cross-DB view
        in fixture mode. Real mode doesn't ship cartera as such — the
        tool wrapper must fall back to ``transfer_mismatches`` (the
        name-keyed procurement variant) instead; we signal that by
        returning ``[]``.
        """
        if self._mode == "real":
            return []
        return await self._dipres.get_transfer_mismatches(
            purchase_order_ids,
            fiscal_year,
            supplier_rut=supplier_rut,
        )


__all__ = ["ConnectorFacade", "Mode"]
