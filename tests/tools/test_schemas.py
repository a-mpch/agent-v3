"""Schema snapshot tests for the `@function_tool` catalog.

These tests pin the LLM-visible surface area of every tool. Any accidental
signature drift (renamed parameter, dropped default, narrowed type) fails
the build. To rewrite the snapshot deliberately, run:

    UPDATE_TOOL_SNAPSHOTS=1 uv run pytest tests/tools/test_schemas.py

See `tests/README.md` for the policy and review checklist.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

SNAPSHOT_PATH = Path(__file__).resolve().parent.parent / "__snapshots__" / "tool_schemas.json"

# Every expected tool name is included. Count == 15.
EXPECTED_TOOL_NAMES: set[str] = {
    "chilecompra_list_top_providers",
    "chilecompra_get_provider_orders",
    "chilecompra_get_provider_tenders",
    "chilecompra_anomaly_candidates",
    "dipres_get_transfers_by_counterpart",
    "dipres_get_transfer_mismatches",
    "ubo_paths_lookup",
    "family_network_check_conflict",
    "dq_entity",
    "dq_relationships",
    "dq_paths",
    "dq_legal_events",
    "dq_assets",
    "dq_diario_search",
    "resolve_supplier_rut",
}


def _load_snapshot() -> dict[str, object]:
    raw = SNAPSHOT_PATH.read_text(encoding="utf-8")
    return json.loads(raw)


def _dump_snapshot(data: dict[str, object]) -> None:
    SNAPSHOT_PATH.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _all_tools() -> list[object]:
    from audit_agents.tools import ALL_TOOLS

    return list(ALL_TOOLS)


def test_all_tools_count_is_fifteen() -> None:
    """The catalog has 14 base tools plus resolve_supplier_rut."""
    tools = _all_tools()
    assert len(tools) == 15, f"expected 15 tools, got {len(tools)}: {[t.name for t in tools]}"


def test_all_expected_tool_names_present() -> None:
    tools = _all_tools()
    names = {t.name for t in tools}
    missing = EXPECTED_TOOL_NAMES - names
    extra = names - EXPECTED_TOOL_NAMES
    assert not missing, f"missing tools: {sorted(missing)}"
    assert not extra, f"unexpected tools: {sorted(extra)}"


def test_tool_schemas_match_snapshot() -> None:
    """Schema drift fails the build; set UPDATE_TOOL_SNAPSHOTS=1 to rewrite."""
    tools = _all_tools()
    current: dict[str, object] = {t.name: t.params_json_schema for t in tools}

    if os.environ.get("UPDATE_TOOL_SNAPSHOTS") == "1":
        _dump_snapshot(current)
        pytest.skip("snapshot rewritten; re-run without UPDATE_TOOL_SNAPSHOTS to verify")

    snapshot = _load_snapshot()
    # Placeholder guard — if the snapshot is still the stub, fail
    # loudly with a clear message so reviewers know to run the update.
    if "__placeholder__" in snapshot:
        pytest.fail(
            "tool_schemas.json is still the placeholder. "
            "Populate it via `UPDATE_TOOL_SNAPSHOTS=1 uv run pytest tests/tools/test_schemas.py`."
        )

    for name, schema in current.items():
        assert name in snapshot, f"tool {name!r} missing from snapshot"
        assert schema == snapshot[name], (
            f"schema drift for tool {name!r}. "
            f"Run `UPDATE_TOOL_SNAPSHOTS=1 uv run pytest tests/tools/test_schemas.py` "
            f"to accept the change."
        )

    # Snapshot-only entries (removed tools) are also drift.
    snapshot_extra = set(snapshot) - set(current)
    assert not snapshot_extra, f"snapshot has stale tools: {sorted(snapshot_extra)}"
