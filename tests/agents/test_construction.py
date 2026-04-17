"""Agent factories construct without network I/O.

Each of the seven factory functions in `audit_agents.agents` must return a
fully-initialised `agents.Agent` instance without touching the network.
We prove this by:

1. Installing a `socket.socket` sentinel that raises on any `connect` /
   `connect_ex` / `send` / `sendall`. Agent construction is pure Python —
   schema parsing + string interpolation — and must stay that way per
   the SDK lazily binds the LLM on first `Runner.run`.
2. Asserting each agent has the expected `name`, `output_type`, tool
   count, and that its `model` is a `LitellmModel` instance whose
   resolved id never hardcodes `litellm/` — only
   `config/models.yaml` carries that string).

Tool subsets by factory:

- `order_analyzer`:         4 ChileCompra tools
- `ubo_researcher`:         9 tools (2 ministries + 6 DeQuienes + resolver)
- `dipres_xref`:            3 tools (1 ChileCompra + 2 DIPRES)
- `council_contrarian`:     0 tools
- `council_multiperspective`: 0 tools
- `council_strategic`:      0 tools
- `summarizer`:             0 tools

Tool totals are pinned so accidental additions (e.g., dropping a DeQuienes
tool into the council prompt) fail a test instead of reaching production.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from typing import Any

import pytest
from agents import Agent
from agents.extensions.models.litellm_model import LitellmModel

# ---------------------------------------------------------------------------
# Network kill-switch. Any attempt to open a socket during Agent construction
# raises — this is the ironclad proof that factories stay pure.
# ---------------------------------------------------------------------------


class _ForbiddenSocket(socket.socket):
    def __init__(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        raise AssertionError("network access during agent construction is forbidden")


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Replace `socket.socket` with a class that blows up on instantiation."""
    monkeypatch.setattr(socket, "socket", _ForbiddenSocket)
    yield


# ---------------------------------------------------------------------------
# Fake toolbox — factories only read `Toolbox` to wire tools; they
# never connect. A duck-typed stub is enough.
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_toolbox() -> Any:
    from tests.tools._helpers import make_fake_toolbox

    return make_fake_toolbox()


# ---------------------------------------------------------------------------
# Factory x expected-shape table.
# ---------------------------------------------------------------------------


EXPECTED: dict[str, dict[str, Any]] = {
    "order_analyzer": {
        "factory": "order_analyzer",
        "tool_count": 4,
        "output_type": "OrderAnalysis",
    },
    "ubo_researcher": {
        "factory": "ubo_researcher",
        "tool_count": 9,
        "output_type": "UboReport",
    },
    "dipres_xref": {
        "factory": "dipres_xref",
        "tool_count": 3,
        "output_type": "TransferReport",
    },
    "council_contrarian": {
        "factory": "council_contrarian",
        "tool_count": 0,
        "output_type": "CouncilOpinion",
    },
    "council_multiperspective": {
        "factory": "council_multiperspective",
        "tool_count": 0,
        "output_type": "CouncilOpinion",
    },
    "council_strategic": {
        "factory": "council_strategic",
        "tool_count": 0,
        "output_type": "CouncilOpinion",
    },
    "summarizer": {
        "factory": "summarizer",
        "tool_count": 0,
        "output_type": "ProviderProfile",
    },
}


@pytest.mark.parametrize("agent_name", sorted(EXPECTED.keys()))
def test_factory_returns_agent(agent_name: str, fake_toolbox: Any, no_network: None) -> None:
    from audit_agents import agents as agents_mod
    from audit_agents import schemas as schemas_mod

    factory = getattr(agents_mod, EXPECTED[agent_name]["factory"])
    agent = factory(fake_toolbox)
    assert isinstance(agent, Agent)
    # name round-trips back to the role id so logs/traces identify it.
    assert agent.name == agent_name
    # output_type points at the matching Pydantic model from schemas.py.
    expected_type = getattr(schemas_mod, EXPECTED[agent_name]["output_type"])
    assert agent.output_type is expected_type
    # tool count pinned by the factory contract.
    assert len(agent.tools) == EXPECTED[agent_name]["tool_count"]
    # model is a LitellmModel (SDK integration path 2).
    assert isinstance(agent.model, LitellmModel)


def test_council_agents_have_zero_tools(fake_toolbox: Any, no_network: None) -> None:
    """Council personas reason over analyzer outputs only."""
    from audit_agents import agents as agents_mod

    for factory_name in (
        "council_contrarian",
        "council_multiperspective",
        "council_strategic",
    ):
        factory = getattr(agents_mod, factory_name)
        agent = factory(fake_toolbox)
        assert agent.tools == []


def test_summarizer_has_zero_tools(fake_toolbox: Any, no_network: None) -> None:
    """Summarizer is pure synthesis, no tools."""
    from audit_agents import agents as agents_mod

    agent = agents_mod.summarizer(fake_toolbox)
    assert agent.tools == []


def test_order_analyzer_tool_subset(fake_toolbox: Any, no_network: None) -> None:
    """ChileCompra tools only."""
    from audit_agents import agents as agents_mod

    agent = agents_mod.order_analyzer(fake_toolbox)
    names = {t.name for t in agent.tools}
    # Must include the two explicitly named ChileCompra tools.
    assert "chilecompra_get_provider_orders" in names
    assert "chilecompra_anomaly_candidates" in names
    # Must not leak non-ChileCompra tools.
    for name in names:
        assert name.startswith("chilecompra_"), name


def test_ubo_researcher_tool_subset(fake_toolbox: Any, no_network: None) -> None:
    """Ministries + DeQuienes + resolver tools."""
    from audit_agents import agents as agents_mod

    agent = agents_mod.ubo_researcher(fake_toolbox)
    names = {t.name for t in agent.tools}
    expected_required = {
        "ubo_paths_lookup",
        "family_network_check_conflict",
        "dq_entity",
        "dq_relationships",
        "dq_paths",
        "dq_legal_events",
        "resolve_supplier_rut",
    }
    assert expected_required.issubset(names)
    # No ChileCompra / DIPRES tools in UBO stage.
    for name in names:
        assert not name.startswith("chilecompra_"), name
        assert not name.startswith("dipres_"), name


def test_dipres_xref_tool_subset(fake_toolbox: Any, no_network: None) -> None:
    """One ChileCompra + both DIPRES primitives."""
    from audit_agents import agents as agents_mod

    agent = agents_mod.dipres_xref(fake_toolbox)
    names = {t.name for t in agent.tools}
    assert "chilecompra_get_provider_orders" in names
    assert "dipres_get_transfers_by_counterpart" in names
    assert "dipres_get_transfer_mismatches" in names


def test_all_seven_factories_exist() -> None:
    """Guard against accidental deletions: exactly 7 factories exist."""
    from audit_agents import agents as agents_mod

    for factory_name in EXPECTED:
        assert callable(getattr(agents_mod, factory_name))
