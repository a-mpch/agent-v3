"""ChileCompra `@function_tool` wrappers.

All four tools:

- Resolve the facade from ``ctx.context.facade`` (the mode-aware
  :class:`~audit_agents.connectors.facade.ConnectorFacade`). No
  module-level pool construction, and no direct reference to
  ``ctx.context.chilecompra``. The facade dispatches fixture vs
  real-mode variants on behalf of the tool.
- Run ``validate_rut`` before touching I/O when a ``supplier_rut`` arg
  is present — a malformed RUT raises ``InvalidRut``, which the
  decorator's ``failure_error_function`` surfaces as a terse
  LLM-visible string.
- Never sleep on error. The connector's asyncpg pool handles reconnect;
  the tool fails fast and lets the LLM decide what to do.
"""

from __future__ import annotations

from typing import Any

from agents import RunContextWrapper, function_tool

from audit_agents.guards import validate_rut
from audit_agents.tools._failure import failure_error


@function_tool(
    name_override="chilecompra_list_top_providers",
    failure_error_function=failure_error("chilecompra_list_top_providers"),
)
async def chilecompra_list_top_providers(
    ctx: RunContextWrapper[Any],
    year: int,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Rank ChileCompra suppliers by total purchase-order amount for a fiscal year.

    Args:
        year: Fiscal year (e.g., 2025).
        limit: Max rows returned.
        offset: Offset for pagination.
    """
    # The facade expects ``top_n``. Honour ``offset`` by slicing the server
    # response; a pure Python slice is fine for the max-100 row count.
    rows = await ctx.context.facade.list_top_providers(year=year, top_n=limit + offset)
    return [r.model_dump() for r in rows[offset:]]


@function_tool(
    name_override="chilecompra_get_provider_orders",
    failure_error_function=failure_error("chilecompra_get_provider_orders"),
)
async def chilecompra_get_provider_orders(
    ctx: RunContextWrapper[Any],
    supplier_rut: str,
    year: int,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """All purchase orders for `supplier_rut` in `year`, ranked by amount."""
    validate_rut(supplier_rut)
    rows = await ctx.context.facade.get_provider_orders(
        supplier_rut,
        fiscal_year=year,
        limit=limit,
    )
    return [r.model_dump() for r in rows]


@function_tool(
    name_override="chilecompra_get_provider_tenders",
    failure_error_function=failure_error("chilecompra_get_provider_tenders"),
)
async def chilecompra_get_provider_tenders(
    ctx: RunContextWrapper[Any],
    supplier_rut: str,
    year: int,
) -> list[dict[str, Any]]:
    """Tenders the supplier won or bid on in `year`."""
    validate_rut(supplier_rut)
    rows = await ctx.context.facade.get_provider_tenders(supplier_rut=supplier_rut, year=year)
    return [r.model_dump() for r in rows]


@function_tool(
    name_override="chilecompra_anomaly_candidates",
    failure_error_function=failure_error("chilecompra_anomaly_candidates"),
)
async def chilecompra_anomaly_candidates(
    ctx: RunContextWrapper[Any],
    supplier_rut: str,
    year: int,
) -> list[dict[str, Any]]:
    """Pre-computed anomaly candidates for `supplier_rut` in `year`."""
    validate_rut(supplier_rut)
    rows = await ctx.context.facade.anomaly_candidates(supplier_rut=supplier_rut, year=year)
    return [r.model_dump() for r in rows]
