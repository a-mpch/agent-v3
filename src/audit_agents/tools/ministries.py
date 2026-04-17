"""Ministries `@function_tool` wrappers.

Both tools resolve the mode-aware :class:`ConnectorFacade` from
``ctx.context.facade`` and validate their RUT input before I/O. The
facade dispatches to ``ubo_paths_lookup`` (fixture) vs ``ubo_paths_real``
(real) on behalf of the tool; the tool does NOT reference
``ctx.context.ministries`` directly.
"""

from __future__ import annotations

from typing import Any

from agents import RunContextWrapper, function_tool

from audit_agents.guards import validate_rut
from audit_agents.tools._failure import failure_error


@function_tool(
    name_override="ubo_paths_lookup",
    failure_error_function=failure_error("ubo_paths_lookup"),
)
async def ubo_paths_lookup(
    ctx: RunContextWrapper[Any],
    supplier_rut: str,
    max_hops: int = 3,
) -> list[dict[str, Any]]:
    """Pre-computed UBO graph rows for `supplier_rut` (up to `max_hops` away)."""
    validate_rut(supplier_rut)
    rows = await ctx.context.facade.ubo_paths(supplier_rut, max_depth=max_hops)
    return [r.model_dump() for r in rows]


@function_tool(
    name_override="family_network_check_conflict",
    failure_error_function=failure_error("family_network_check_conflict"),
)
async def family_network_check_conflict(
    ctx: RunContextWrapper[Any],
    provider_rut: str,
) -> list[dict[str, Any]]:
    """Flag any family-network conflict where `provider_rut` is the supplier side."""
    validate_rut(provider_rut)
    rows = await ctx.context.facade.family_conflicts(provider_rut)
    return [r.model_dump() for r in rows]
