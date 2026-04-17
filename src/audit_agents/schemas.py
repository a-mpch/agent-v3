"""Pydantic v2 schemas.

Explicit class definitions; the Agents SDK derives JSON schemas from these
and the council aggregator reads literal field names on them. `Severity`
is a `StrEnum` so it round-trips through JSONB without the value/name
tuple-of-lies that plain `Enum` suffers from.

Every model that crosses the LLM boundary (agent output types) carries
`model_config = ConfigDict(extra='forbid')`: a hallucinated extra field
in a structured-output reply fails fast rather than getting silently
dropped and then blamed on the downstream stage.

`SupplierRutResolution` is re-exported from `audit_agents.tools.supplier_rut`.
The re-export keeps a single canonical class while letting callers do
`from audit_agents.schemas import SupplierRutResolution`.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

# Keep SupplierRutResolution as a single source of truth and re-export it here
# so consumers can `from audit_agents.schemas import SupplierRutResolution`.
from audit_agents.tools.supplier_rut import SupplierRutResolution as SupplierRutResolution

# ---------------------------------------------------------------------------
# Severity.
# ---------------------------------------------------------------------------


class Severity(StrEnum):
    """Six-valued severity ladder used end-to-end.

    Declaration order is *load-bearing*: `council.runner._ORDINAL` relies on
    NONE..CRITICAL being 0..4 respectively, and the `audit_results` CHECK
    constraint uses these strings verbatim. Any reorder breaks deterministic
    council aggregation.
    """

    NONE = "NONE"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"
    UNDETERMINED = "UNDETERMINED"


# ---------------------------------------------------------------------------
# Provider metadata — round-1 council input.
# ---------------------------------------------------------------------------


class ProviderMeta(BaseModel):
    """Minimal provider-level facts the council cites in opinions."""

    model_config = ConfigDict(frozen=True)

    supplier_rut: str
    supplier_name: str
    fiscal_year: int
    total_spend_clp: int


# ---------------------------------------------------------------------------
# Order Analyzer stage.
# ---------------------------------------------------------------------------


class FlaggedOrder(BaseModel):
    """Single flagged purchase order from the order analyzer."""

    model_config = ConfigDict(frozen=True)

    order_id: str
    flag_codes: list[str]
    reasoning: str
    confidence: float = Field(ge=0.0, le=1.0)


class OrderAnalysis(BaseModel):
    """Stage-1 output."""

    model_config = ConfigDict(extra="forbid")

    supplier_rut: str
    fiscal_year: int
    total_orders_reviewed: int
    flagged: list[FlaggedOrder]


# ---------------------------------------------------------------------------
# UBO Researcher stage.
# ---------------------------------------------------------------------------


class Person(BaseModel):
    """Natural person surfaced in the UBO graph."""

    model_config = ConfigDict(frozen=True)

    rut: str
    name: str | None
    role: Literal["beneficial_owner", "director", "representative", "shareholder"]
    ownership_pct: float | None
    hops_from_supplier: int


class FamilyConflict(BaseModel):
    """Employee-family bridge between a UBO and a public buyer."""

    model_config = ConfigDict(frozen=True)

    employee_rut: str
    employee_name: str | None
    employee_org: str | None
    relationship: str
    family_rut: str
    path_description: str


class UboReport(BaseModel):
    """Stage-2 output."""

    model_config = ConfigDict(extra="forbid")

    supplier_rut: str
    status: Literal["resolved", "partial", "unavailable"]
    owners: list[Person]
    family_conflicts: list[FamilyConflict]
    notes: str


# Alias for callers using the alternative stage name.
UBOAnalysis = UboReport


# ---------------------------------------------------------------------------
# DIPRES Cross-Referencer stage.
# ---------------------------------------------------------------------------


class TransferMismatch(BaseModel):
    """One counterpart-mismatch row from `dipres_get_transfer_mismatches`."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    expected_counterpart_rut: str
    actual_counterpart_rut: str
    amount_clp: int
    transfer_date: str


class TransferReport(BaseModel):
    """Stage-3 output."""

    model_config = ConfigDict(extra="forbid")

    supplier_rut: str
    fiscal_year: int
    total_dipres_clp: int
    matched_counterpart_clp: int
    mismatches: list[TransferMismatch]
    notes: str


# Alias for callers using the alternative stage name.
DipresCrossReference = TransferReport


# ---------------------------------------------------------------------------
# Council.
# ---------------------------------------------------------------------------


class CouncilOpinion(BaseModel):
    """One council member's opinion for one round.

    `personality` ∈ {contrarian, multiperspective, strategic}; `persona_name`
    is the shaka character label the UI surfaces. `round` is 1 or 2.
    """

    model_config = ConfigDict(extra="forbid")

    personality: Literal["contrarian", "multiperspective", "strategic"]
    persona_name: str
    model: str
    round: int = Field(ge=1, le=2)
    severity: Severity
    reasoning: str
    dissent_summary: str | None = None


class CouncilVerdict(BaseModel):
    """Final council output."""

    model_config = ConfigDict(extra="forbid")

    opinions: list[CouncilOpinion]
    aggregate_severity: Severity
    aggregation_rule: str


# Backwards-compatible alias for older prompt/schema references.
CouncilAggregate = CouncilVerdict


# ---------------------------------------------------------------------------
# Lineage / summarizer.
# ---------------------------------------------------------------------------


class EvidenceRef(BaseModel):
    """JSONPath-like pointer into a persisted pipeline_state row.

    The locator grammar is:

        pipeline_state[job=<job_id>, stage=<stage_name>].<dotted.path>[<index>]

    The `lineage.py` resolver parses this to hydrate raw rows for the auditor
    read CLI.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["order", "ubo_path", "transfer", "council_opinion"]
    stage: str
    locator: str


class ProviderProfile(BaseModel):
    """Final summarizer output. Narrative is Spanish, <=500 words."""

    model_config = ConfigDict(extra="forbid")

    supplier_rut: str
    supplier_name: str
    fiscal_year: int
    aggregate_severity: Severity
    narrative: str
    evidence_refs: list[EvidenceRef]
    recommended_actions: list[str]


# ---------------------------------------------------------------------------
# Pipeline driver inputs / outputs.
# ---------------------------------------------------------------------------


class ProviderJob(BaseModel):
    """Minimal job descriptor the pipeline driver consumes.

    `job_id` is the BIGSERIAL primary key of the `provider_jobs` row; callers
    must have created the row before calling `run_provider_pipeline`.
    """

    model_config = ConfigDict(frozen=True)

    job_id: int
    supplier_rut: str
    fiscal_year: int
    audit_run_id: UUID
    priority: int = 5


class AuditResultRow(BaseModel):
    """The `audit_results` row the pipeline driver persists.

    Mirrors the audit-result DDL. `aggregate_severity` is `UNDETERMINED` if
    the council dissented into invalidity or the cost cap fired; both cases
    populate `note`.
    """

    model_config = ConfigDict(frozen=True)

    audit_run_id: UUID
    supplier_rut: str
    fiscal_year: int
    aggregate_severity: Severity
    total_dollars: Decimal = Field(default=Decimal("0"))
    note: str | None = None


class PipelineResult(BaseModel):
    """Wraps the final outcome of `run_provider_pipeline`.

    `halted_at_stage` is populated when the driver halted early (cost
    cap, schema failure, etc.); `None` otherwise.
    """

    model_config = ConfigDict(frozen=True)

    audit_result: AuditResultRow
    stages_completed: list[str]
    total_dollars: Decimal = Field(default=Decimal("0"))
    halted_at_stage: str | None = None


__all__ = [
    "AuditResultRow",
    "CouncilAggregate",
    "CouncilOpinion",
    "CouncilVerdict",
    "DipresCrossReference",
    "EvidenceRef",
    "FamilyConflict",
    "FlaggedOrder",
    "OrderAnalysis",
    "Person",
    "PipelineResult",
    "ProviderJob",
    "ProviderMeta",
    "ProviderProfile",
    "Severity",
    "SupplierRutResolution",
    "TransferMismatch",
    "TransferReport",
    "UBOAnalysis",
    "UboReport",
]
