"""Input-guardrail coverage: every RUT-taking tool rejects malformed RUTs.

The tool's `failure_error_function` converts the `InvalidRut` raised by
`guards.validate_rut` into a terse `<tool> failed: InvalidRut` string —
that is what the LLM sees. No stack traces leak.
"""

from __future__ import annotations

import pytest

from ._helpers import invoke_tool, make_fake_toolbox

# (tool_attr_in_ALL_TOOLS, argument_dict_with_bad_rut).
#
# We describe each tool by its published name because that's the only stable
# identifier; the helper below resolves it from `ALL_TOOLS` at test time.
RUT_TOOLS: list[tuple[str, dict[str, object]]] = [
    ("chilecompra_get_provider_orders", {"supplier_rut": "BAD_RUT", "year": 2025}),
    ("chilecompra_get_provider_tenders", {"supplier_rut": "BAD_RUT", "year": 2025}),
    ("chilecompra_anomaly_candidates", {"supplier_rut": "BAD_RUT", "year": 2025}),
    ("dipres_get_transfers_by_counterpart", {"rut": "BAD_RUT", "year": 2025}),
    ("dipres_get_transfer_mismatches", {"supplier_rut": "BAD_RUT", "year": 2025}),
    ("ubo_paths_lookup", {"supplier_rut": "BAD_RUT"}),
    ("family_network_check_conflict", {"provider_rut": "BAD_RUT"}),
    ("dq_entity", {"rut": "BAD_RUT"}),
    ("dq_relationships", {"rut": "BAD_RUT"}),
    ("dq_legal_events", {"rut": "BAD_RUT"}),
    ("dq_assets", {"rut": "BAD_RUT", "kind": "properties"}),
]


def _tool_by_name(name: str) -> object:
    from audit_agents.tools import ALL_TOOLS

    for t in ALL_TOOLS:
        if t.name == name:
            return t
    raise AssertionError(f"tool {name!r} not in ALL_TOOLS")


@pytest.mark.parametrize(("tool_name", "args"), RUT_TOOLS, ids=[t[0] for t in RUT_TOOLS])
async def test_rut_guardrail_returns_terse_string(tool_name: str, args: dict[str, object]) -> None:
    tool = _tool_by_name(tool_name)
    tb = make_fake_toolbox()
    result = await invoke_tool(tool, tb, args)

    # `failure_error_function` returns a plain string to the LLM.
    assert isinstance(result, str), f"expected string, got {type(result).__name__}: {result!r}"
    assert result == f"{tool_name} failed: InvalidRut", (
        f"tool {tool_name!r} returned {result!r}; expected terse InvalidRut string"
    )
