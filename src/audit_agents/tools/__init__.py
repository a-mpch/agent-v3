"""`@function_tool`-decorated catalog.

`ALL_TOOLS` is the stable, ordered list of every tool the agents can bind. The
ordering is by logical pipeline stage (chilecompra → ministries → dipres →
dequienes → resolver) rather than alphabetical; this keeps the tool-list in
agent-facing logs intuitive for humans reading pipeline traces.

`tests/tools/test_schemas.py` pins both the count and the names.

Every tool MUST wire its `failure_error_function` via
`audit_agents.tools._failure.failure_error(<tool_name>)`. That helper
splits internal bugs (AttributeError/TypeError/…) from upstream
failures so the LLM can't hallucinate narratives over broken tooling.
"""

from __future__ import annotations

from agents import FunctionTool

from audit_agents.tools.chilecompra import (
    chilecompra_anomaly_candidates,
    chilecompra_get_provider_orders,
    chilecompra_get_provider_tenders,
    chilecompra_list_top_providers,
)
from audit_agents.tools.dequienes import (
    dq_assets,
    dq_diario_search,
    dq_entity,
    dq_legal_events,
    dq_paths,
    dq_relationships,
)
from audit_agents.tools.dipres import (
    dipres_get_transfer_mismatches,
    dipres_get_transfers_by_counterpart,
)
from audit_agents.tools.ministries import (
    family_network_check_conflict,
    ubo_paths_lookup,
)
from audit_agents.tools.supplier_rut import (
    Candidate,
    ResolutionMethod,
    SupplierRutResolution,
    resolve_supplier_rut,
)

ALL_TOOLS: list[FunctionTool] = [
    # ChileCompra (4).
    chilecompra_list_top_providers,
    chilecompra_get_provider_orders,
    chilecompra_get_provider_tenders,
    chilecompra_anomaly_candidates,
    # Ministries (2).
    ubo_paths_lookup,
    family_network_check_conflict,
    # DIPRES (2).
    dipres_get_transfers_by_counterpart,
    dipres_get_transfer_mismatches,
    # DeQuienes (6).
    dq_entity,
    dq_relationships,
    dq_paths,
    dq_legal_events,
    dq_assets,
    dq_diario_search,
    # Resolver.
    resolve_supplier_rut,
]


__all__ = [
    "ALL_TOOLS",
    "Candidate",
    "ResolutionMethod",
    "SupplierRutResolution",
    "chilecompra_anomaly_candidates",
    "chilecompra_get_provider_orders",
    "chilecompra_get_provider_tenders",
    "chilecompra_list_top_providers",
    "dipres_get_transfer_mismatches",
    "dipres_get_transfers_by_counterpart",
    "dq_assets",
    "dq_diario_search",
    "dq_entity",
    "dq_legal_events",
    "dq_paths",
    "dq_relationships",
    "family_network_check_conflict",
    "resolve_supplier_rut",
    "ubo_paths_lookup",
]
