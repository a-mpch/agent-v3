"""Package skeleton exists and imports cleanly.

Downstream code imports modules as `from audit_agents.x import y`; this
test pins that the expected module map is in place.
"""

from __future__ import annotations

import importlib

SUBMODULES = (
    "audit_agents",
    "audit_agents.config",
    "audit_agents.connectors",
    "audit_agents.tools",
    "audit_agents.agents",
    "audit_agents.pipeline",
    "audit_agents.queue",
    "audit_agents.cli",
    "audit_agents.council",
    "audit_agents.lineage",
    "audit_agents.guards",
    "audit_agents.toolbox",
    "audit_agents.primitives",
    "audit_agents.prompts",
    "audit_agents.schemas",
    "audit_agents.obs",
    "audit_agents.cache",
)


def test_all_submodules_importable() -> None:
    for name in SUBMODULES:
        importlib.import_module(name)


def test_version_is_phase1() -> None:
    import audit_agents

    assert audit_agents.__version__ == "0.1.0"
