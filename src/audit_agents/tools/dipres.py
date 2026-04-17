"""DIPRES `@function_tool` wrappers.

Both tools resolve the mode-aware :class:`ConnectorFacade` from
``ctx.context.facade`` and run ``validate_rut`` on their RUT input
before any I/O. The tools do NOT reference ``ctx.context.dipres`` /
``ctx.context.chilecompra`` directly; the facade dispatches fixture vs
real-mode variants.

``dipres_get_transfer_mismatches`` assembles a cross-DB view in Python
because the relevant tables can live behind separate pools:

  1. ``ctx.context.facade.get_provider_orders(...)`` → supplier's
     OC ids for the year (chilecompra container).
  2. ``ctx.context.facade.transfer_mismatches_raw(oc_ids, year,
     supplier_rut=...)`` → raw cartera transfers on those OCs (DIPRES
     container in fixture mode; empty list in real mode — no cartera
      may be unavailable in real mode.
  3. ``ctx.context.alias_repo.allowed_counterparts(supplier_rut)`` →
     allow-list for the supplier (app DB container).
  4. Python filters out rows where ``counterpart_rut ==
     supplier_rut`` (self-exemption) or ``counterpart_rut in
     allowed_counterparts``.
"""

from __future__ import annotations

from typing import Any

from agents import RunContextWrapper, function_tool

from audit_agents.guards import validate_rut
from audit_agents.tools._failure import failure_error


@function_tool(
    name_override="dipres_get_transfers_by_counterpart",
    failure_error_function=failure_error("dipres_get_transfers_by_counterpart"),
)
async def dipres_get_transfers_by_counterpart(
    ctx: RunContextWrapper[Any],
    rut: str,
    year: int,
) -> list[dict[str, Any]]:
    """All DIPRES cartera transfers where `rut` is the counterpart in `year`."""
    validate_rut(rut)
    rows = await ctx.context.facade.transfers_by_counterpart(rut, fiscal_year=year)
    return [r.model_dump() for r in rows]


@function_tool(
    name_override="dipres_get_transfer_mismatches",
    failure_error_function=failure_error("dipres_get_transfer_mismatches"),
)
async def dipres_get_transfer_mismatches(
    ctx: RunContextWrapper[Any],
    supplier_rut: str,
    year: int,
) -> list[dict[str, Any]]:
    """Transfers routed to a counterpart outside the supplier allow-list.

    Cross-DB view assembled from three pools. See module docstring.
    """
    validate_rut(supplier_rut)

    # Supplier's purchase-order ids.
    orders = await ctx.context.facade.get_provider_orders(supplier_rut, fiscal_year=year)
    # Iterate even if the return type is a different shape (test fakes
    # return a list of dicts or Order models; both support `.order_id` /
    # `["order_id"]`). We access the attribute and fall back to mapping
    # access so the tool is robust to repo refactors.
    order_ids: list[str] = []
    for o in orders:
        oid = getattr(o, "order_id", None)
        if oid is None and isinstance(o, dict):
            oid = o.get("order_id") or o.get("id")
        if oid is not None:
            order_ids.append(str(oid))

    if not order_ids:
        # No OCs → no transfers → no mismatches. Fast-path exit.
        return []

    # Raw cartera transfers for those OCs.
    raw_rows = await ctx.context.facade.transfer_mismatches_raw(
        order_ids,
        fiscal_year=year,
        supplier_rut=supplier_rut,
    )

    # Allow-list. Absent ``alias_repo`` we
    # fail closed (no allow-list entries → every non-self counterpart
    # is a mismatch).
    alias_repo = getattr(ctx.context, "alias_repo", None)
    if alias_repo is not None:
        allowed: set[str] = await alias_repo.allowed_counterparts(supplier_rut)
    else:
        allowed = set()

    # Python filter. ``expected == actual`` is the self-RUT exemption;
    # ``actual in allowed`` filters whitelisted assignees.
    mismatches = [
        r
        for r in raw_rows
        if r.actual_counterpart_rut != supplier_rut and r.actual_counterpart_rut not in allowed
    ]
    return [r.model_dump() for r in mismatches]
