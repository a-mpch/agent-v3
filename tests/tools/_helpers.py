"""Test helpers shared across tests/tools/*.

Provides a minimal fake `Toolbox` that lets us drive `FunctionTool.on_invoke_tool`
the same way `agents.Runner` does, without touching Postgres, httpx, or the
real DeQuienes service.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from agents.tool_context import ToolContext


class _RecorderBucket:
    """Drop-in TokenBucket for tests.

    Counts `acquire()` calls so tests can assert the I5 code path fired,
    without paying the real bucket's wall-clock delay.
    """

    def __init__(self) -> None:
        self.acquires = 0

    async def acquire(self, max_wait_sec: float | None = None) -> None:
        self.acquires += 1


@dataclass
class FakeRepo:
    """Behavioural stub for a connector repo; each attribute is a fake method."""

    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = field(default_factory=list)
    raises: dict[str, BaseException] = field(default_factory=dict)
    returns: dict[str, Any] = field(default_factory=dict)

    def make(self, name: str):  # type: ignore[no-untyped-def]
        async def _call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            if name in self.raises:
                raise self.raises[name]
            return self.returns.get(name, [])

        return _call


@dataclass
class FakeCache:
    """Disk-cache double that stores values in memory."""

    data: dict[tuple[str, str], bytes] = field(default_factory=dict)

    def get(self, bucket: str, key: str) -> bytes | None:
        return self.data.get((bucket, key))

    def set(
        self,
        bucket: str,
        key: str,
        value: bytes,
        *,
        ttl_sec: float | None = None,
    ) -> None:
        self.data[(bucket, key)] = value


class _FacadeForwarder:
    """Fixture-mode facade double that forwards to the supplied fake repos.

    Every ``@function_tool`` calls ``ctx.context.facade.<method>``
    rather than ``ctx.context.{chilecompra,ministries,dipres}.<method>``.
    Legacy test fixtures pass plain repo fakes; this forwarder bridges
    the two worlds by re-implementing the facade's fixture-mode surface
    against whichever repo attribute the caller wired up.

    The shape is load-bearing — each method matches the real
    :class:`~audit_agents.connectors.facade.ConnectorFacade` signature
    so a test that swaps the forwarder for the real facade (via a
    built Toolbox) gets identical behaviour.
    """

    def __init__(
        self,
        *,
        chilecompra: Any,
        ministries: Any,
        dipres: Any,
    ) -> None:
        self._cc = chilecompra
        self._mi = ministries
        self._di = dipres
        self.mode = "fixture"

    async def list_top_providers(self, *, year: int, top_n: int) -> Any:
        return await self._cc.list_top_providers(year=year, top_n=top_n)

    async def get_provider_orders(
        self,
        supplier_rut: str,
        *,
        fiscal_year: int,
        limit: int = 30,
        suspicious_only: bool = True,
    ) -> Any:
        return await self._cc.get_provider_orders(
            supplier_rut=supplier_rut,
            year=fiscal_year,
            limit=limit,
            suspicious_only=suspicious_only,
        )

    async def get_provider_tenders(
        self,
        *,
        supplier_rut: str,
        year: int,
    ) -> Any:
        return await self._cc.get_provider_tenders(supplier_rut=supplier_rut, year=year)

    async def anomaly_candidates(
        self,
        *,
        supplier_rut: str,
        year: int,
    ) -> Any:
        return await self._cc.anomaly_candidates(supplier_rut=supplier_rut, year=year)

    async def search_by_name_exact(self, name: str) -> Any:
        return await self._cc.search_by_name_exact(name)

    async def ubo_paths(self, supplier_rut: str, *, max_depth: int = 5) -> Any:
        return await self._mi.ubo_paths_lookup(rut=supplier_rut, max_hops=max_depth)

    async def family_conflicts(self, supplier_rut: str, *, period_year: int | None = None) -> Any:
        del period_year  # fixture path ignores year
        return await self._mi.list_family_conflicts(rut=supplier_rut)

    async def transfers_by_counterpart(
        self,
        counterpart_rut: str,
        *,
        fiscal_year: int,
        limit: int = 30,
    ) -> Any:
        del limit  # fixture fake ignores limit
        return await self._di.get_transfers_by_counterpart(rut=counterpart_rut, year=fiscal_year)

    async def transfer_mismatches_raw(
        self,
        purchase_order_ids: list[str],
        *,
        fiscal_year: int,
        supplier_rut: str,
    ) -> Any:
        return await self._di.get_transfer_mismatches(
            purchase_order_ids,
            fiscal_year,
            supplier_rut=supplier_rut,
        )


def make_fake_toolbox(
    *,
    chilecompra: Any | None = None,
    ministries: Any | None = None,
    dipres: Any | None = None,
    dequienes: Any | None = None,
    dq_bucket: Any | None = None,
    cache: Any | None = None,
    facade: Any | None = None,
) -> Any:
    """Build a duck-typed object with the Toolbox attributes the tools read.

    We use a plain `SimpleNamespace` rather than the real dataclass so tests
    can fail on the missing tool itself, not on toolbox construction. The
    real Toolbox is validated separately by the singleton tests.

    ``facade`` is auto-synthesised from the supplied repo fakes
    (fixture-mode forwarder) unless an explicit facade double is passed.
    Legacy call sites that only set ``chilecompra``/``ministries``/``dipres``
    continue to work unchanged.
    """
    from types import SimpleNamespace

    cc = chilecompra or object()
    mi = ministries or object()
    di = dipres or object()
    facade_obj = (
        facade if facade is not None else _FacadeForwarder(chilecompra=cc, ministries=mi, dipres=di)
    )
    return SimpleNamespace(
        chilecompra=cc,
        ministries=mi,
        dipres=di,
        dequienes=dequienes or object(),
        dq_bucket=dq_bucket if dq_bucket is not None else _RecorderBucket(),
        cache=cache if cache is not None else FakeCache(),
        facade=facade_obj,
    )


def make_tool_context(toolbox: Any, tool_name: str, args: dict[str, Any]) -> ToolContext[Any]:
    return ToolContext(
        context=toolbox,
        tool_name=tool_name,
        tool_call_id=f"call-{tool_name}",
        tool_arguments=json.dumps(args),
    )


async def invoke_tool(tool: Any, toolbox: Any, args: dict[str, Any]) -> Any:
    """Drive a `FunctionTool` the same way `Runner._execute_tool` does."""
    ctx = make_tool_context(toolbox, tool.name, args)
    return await tool.on_invoke_tool(ctx, json.dumps(args))
