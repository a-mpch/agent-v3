"""DeQuienes `@function_tool` wrappers.

Every tool in this file begins with `await ctx.context.dq_bucket.acquire()`.
The bucket is the process-singleton `TokenBucket` wired by `build_toolbox`.
Any tool that skips the acquire would give DeQuienes >= 2 r/s traffic under
concurrency; `tests/tools/test_invariant_i5.py` probes this file at the AST
level and fails on omission.
"""

from __future__ import annotations

from typing import Any, Literal

from agents import RunContextWrapper, function_tool

from audit_agents.guards import validate_rut
from audit_agents.tools._failure import failure_error


@function_tool(
    name_override="dq_entity",
    failure_error_function=failure_error("dq_entity"),
)
async def dq_entity(
    ctx: RunContextWrapper[Any],
    rut: str,
) -> dict[str, Any]:
    """DeQuienes entity profile for `rut`."""
    validate_rut(rut)
    await ctx.context.dq_bucket.acquire()
    entity = await ctx.context.dequienes.entity(rut)
    if hasattr(entity, "model_dump"):
        return dict(entity.model_dump())
    return dict(entity)


@function_tool(
    name_override="dq_relationships",
    failure_error_function=failure_error("dq_relationships"),
)
async def dq_relationships(
    ctx: RunContextWrapper[Any],
    rut: str,
    distance: int = 2,
    direction: Literal["IN", "OUT", "BOTH"] = "BOTH",
) -> list[dict[str, Any]]:
    """DeQuienes ownership/relationship graph for `rut`.

    Args:
        rut: Target entity RUT.
        distance: Graph traversal depth (1-3).
        direction: Edge direction filter.
    """
    validate_rut(rut)
    if not (1 <= distance <= 3):
        raise ValueError(f"distance must be 1..3, got {distance}")
    await ctx.context.dq_bucket.acquire()
    rows = await ctx.context.dequienes.relationships(rut, distance=distance, direction=direction)
    return [r.model_dump() if hasattr(r, "model_dump") else dict(r) for r in rows]


@function_tool(
    name_override="dq_paths",
    failure_error_function=failure_error("dq_paths"),
)
async def dq_paths(
    ctx: RunContextWrapper[Any],
    list_a: list[str],
    list_b: list[str],
    max_hops: int = 3,
) -> list[dict[str, Any]]:
    """Shortest paths between two RUT lists."""
    if not list_a or not list_b:
        raise ValueError("list_a and list_b must be non-empty")
    if len(list_a) > 20 or len(list_b) > 20:
        raise ValueError("list_a / list_b length must be <= 20")
    if not (1 <= max_hops <= 3):
        raise ValueError(f"max_hops must be 1..3, got {max_hops}")
    for r in list_a:
        validate_rut(r)
    for r in list_b:
        validate_rut(r)
    await ctx.context.dq_bucket.acquire()
    rows = await ctx.context.dequienes.paths(list_a=list_a, list_b=list_b, max_hops=max_hops)
    return [r.model_dump() if hasattr(r, "model_dump") else dict(r) for r in rows]


@function_tool(
    name_override="dq_legal_events",
    failure_error_function=failure_error("dq_legal_events"),
)
async def dq_legal_events(
    ctx: RunContextWrapper[Any],
    rut: str,
    page: int = 1,
) -> list[dict[str, Any]]:
    """Diario-Oficial / legal events for `rut`."""
    validate_rut(rut)
    await ctx.context.dq_bucket.acquire()
    rows = await ctx.context.dequienes.legal_events(rut, page=page)
    return [r.model_dump() if hasattr(r, "model_dump") else dict(r) for r in rows]


@function_tool(
    name_override="dq_assets",
    failure_error_function=failure_error("dq_assets"),
)
async def dq_assets(
    ctx: RunContextWrapper[Any],
    rut: str,
    kind: Literal["properties", "vehicles", "locations"] = "properties",
) -> list[dict[str, Any]]:
    """Assets linked to `rut` — properties / vehicles / locations."""
    validate_rut(rut)
    await ctx.context.dq_bucket.acquire()
    rows = await ctx.context.dequienes.assets(rut, kind=kind)
    return [r.model_dump() if hasattr(r, "model_dump") else dict(r) for r in rows]


@function_tool(
    name_override="dq_diario_search",
    failure_error_function=failure_error("dq_diario_search"),
)
async def dq_diario_search(
    ctx: RunContextWrapper[Any],
    query: str,
    kind: Literal["constituciones", "nombramientos", "todos"] = "todos",
) -> list[dict[str, Any]]:
    """Diario Oficial full-text search (no RUT input — `query` is plain text)."""
    if not query.strip():
        raise ValueError("query must be non-empty")
    await ctx.context.dq_bucket.acquire()
    rows = await ctx.context.dequienes.diario_search(query, kind=kind)
    return [r.model_dump() if hasattr(r, "model_dump") else dict(r) for r in rows]
