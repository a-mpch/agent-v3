"""No network I/O during import or `model_for` resolution.

Monkey-patches `socket.socket` to raise on any attempt to open a socket,
then imports every submodule and calls `model_for("council_contrarian")`.
Proves the "no network at startup" invariant that later phases depend on.
"""

from __future__ import annotations

import importlib
import socket
import sys
from typing import Any


class _NetworkBlocked(RuntimeError):
    pass


def _raise(*_args: Any, **_kwargs: Any) -> Any:
    raise _NetworkBlocked("socket creation is forbidden during import/startup")


def _purge_audit_agents_modules() -> None:
    """Force a fresh import so the patched socket is the one used."""
    for name in list(sys.modules):
        if name == "audit_agents" or name.startswith("audit_agents."):
            del sys.modules[name]


def test_no_socket_during_package_import(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _purge_audit_agents_modules()

    monkeypatch.setattr(socket, "socket", _raise)
    monkeypatch.setattr(socket, "create_connection", _raise)
    if hasattr(socket, "getaddrinfo"):
        monkeypatch.setattr(socket, "getaddrinfo", _raise)

    submodules = (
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
    for name in submodules:
        importlib.import_module(name)


def test_no_socket_during_model_for(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _purge_audit_agents_modules()

    # Import first (before the patch) so the YAML load path's dependencies
    # are already resolved, then re-patch and verify `model_for` itself is
    # pure-fs + pyyaml.
    import audit_agents.config as config_mod

    monkeypatch.setattr(socket, "socket", _raise)
    monkeypatch.setattr(socket, "create_connection", _raise)

    cfg = config_mod.model_for("council_contrarian")
    assert cfg.litellm_model_id == "litellm/xai/grok-4.20-reasoning"
