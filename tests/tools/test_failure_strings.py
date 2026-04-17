"""Every tool returns `<name> failed: <ExcType>` — no stack traces.

We force an underlying `RuntimeError('boom')` from whatever method the tool
delegates to, then assert the LLM-visible result is the terse canonical
string. This proves `failure_error_function` is wired on every tool.
"""

from __future__ import annotations

import pytest

from ._helpers import FakeRepo, invoke_tool, make_fake_toolbox


class _BoomBucket:
    """Token bucket that proceeds silently; we want the *downstream* call to boom."""

    async def acquire(self, max_wait_sec: float | None = None) -> None:
        return None


class _BoomDeQuienes:
    """Every method raises RuntimeError('boom')."""

    def __init__(self) -> None:
        self.exc = RuntimeError("boom")

    async def entity(self, *a: object, **kw: object) -> object:
        raise self.exc

    async def relationships(self, *a: object, **kw: object) -> object:
        raise self.exc

    async def paths(self, *a: object, **kw: object) -> object:
        raise self.exc

    async def legal_events(self, *a: object, **kw: object) -> object:
        raise self.exc

    async def assets(self, *a: object, **kw: object) -> object:
        raise self.exc

    async def diario_search(self, *a: object, **kw: object) -> object:
        raise self.exc

    async def search_by_name(self, *a: object, **kw: object) -> object:
        raise self.exc

    async def search_by_rut_prefix(self, *a: object, **kw: object) -> object:
        raise self.exc


def _fake_chilecompra() -> object:
    repo = FakeRepo()
    # Populate every method the chilecompra tools call with a raising stub.
    for name in (
        "list_top_providers",
        "get_provider_orders",
        "get_provider_tenders",
        "anomaly_candidates",
    ):
        repo.raises[name] = RuntimeError("boom")

    class _Wrap:
        pass

    wrap = _Wrap()
    for name in (
        "list_top_providers",
        "get_provider_orders",
        "get_provider_tenders",
        "anomaly_candidates",
    ):
        setattr(wrap, name, repo.make(name))
    return wrap


def _fake_ministries() -> object:
    repo = FakeRepo()
    for name in ("ubo_paths_lookup", "list_family_conflicts"):
        repo.raises[name] = RuntimeError("boom")

    class _Wrap:
        pass

    wrap = _Wrap()
    for name in ("ubo_paths_lookup", "list_family_conflicts"):
        setattr(wrap, name, repo.make(name))
    return wrap


def _fake_dipres() -> object:
    repo = FakeRepo()
    for name in ("get_transfers_by_counterpart", "get_transfer_mismatches"):
        repo.raises[name] = RuntimeError("boom")

    class _Wrap:
        pass

    wrap = _Wrap()
    for name in ("get_transfers_by_counterpart", "get_transfer_mismatches"):
        setattr(wrap, name, repo.make(name))
    return wrap


def _make_toolbox_with_booms() -> object:
    return make_fake_toolbox(
        chilecompra=_fake_chilecompra(),
        ministries=_fake_ministries(),
        dipres=_fake_dipres(),
        dequienes=_BoomDeQuienes(),
        dq_bucket=_BoomBucket(),
    )


# Valid fixture RUT (check-digit validates under the algorithm).
_RUT = "11111111-1"

# Each tool + a valid arg dict that would normally succeed — we force the
# underlying connector to raise RuntimeError("boom").
TOOL_CASES: list[tuple[str, dict[str, object]]] = [
    ("chilecompra_list_top_providers", {"year": 2025, "top_n": 5}),
    ("chilecompra_get_provider_orders", {"supplier_rut": _RUT, "year": 2025}),
    ("chilecompra_get_provider_tenders", {"supplier_rut": _RUT, "year": 2025}),
    ("chilecompra_anomaly_candidates", {"supplier_rut": _RUT, "year": 2025}),
    ("dipres_get_transfers_by_counterpart", {"rut": _RUT, "year": 2025}),
    ("dipres_get_transfer_mismatches", {"supplier_rut": _RUT, "year": 2025}),
    ("ubo_paths_lookup", {"supplier_rut": _RUT}),
    ("family_network_check_conflict", {"provider_rut": _RUT}),
    ("dq_entity", {"rut": _RUT}),
    ("dq_relationships", {"rut": _RUT}),
    ("dq_paths", {"list_a": [_RUT], "list_b": [_RUT], "max_hops": 2}),
    ("dq_legal_events", {"rut": _RUT}),
    ("dq_assets", {"rut": _RUT, "kind": "properties"}),
    ("dq_diario_search", {"query": "ACME SPA", "kind": "todos"}),
]


def _tool_by_name(name: str) -> object:
    from audit_agents.tools import ALL_TOOLS

    for t in ALL_TOOLS:
        if t.name == name:
            return t
    raise AssertionError(f"tool {name!r} not in ALL_TOOLS")


@pytest.mark.parametrize(("tool_name", "args"), TOOL_CASES, ids=[t[0] for t in TOOL_CASES])
async def test_failure_string_is_terse(tool_name: str, args: dict[str, object]) -> None:
    tool = _tool_by_name(tool_name)
    tb = _make_toolbox_with_booms()
    result = await invoke_tool(tool, tb, args)

    assert isinstance(result, str), f"expected string, got {type(result).__name__}"
    assert result == f"{tool_name} failed: RuntimeError", (
        f"tool {tool_name!r} returned {result!r}; expected terse RuntimeError string"
    )
    # Structural: no stack-trace bleed.
    assert "Traceback" not in result
    assert "boom" not in result  # the exception message must NOT leak
