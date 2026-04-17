"""Pydantic v2 schema round-trip tests.

Every schema model must:

1. Construct from a valid dict built from canonical field names.
2. Round-trip: `Model(**m.model_dump()) == m`.
3. Raise `ValidationError` on a missing required field.
4. Raise `ValidationError` on an unknown field (extra='forbid' applied to
   outputs that cross the LLM boundary).

The council aggregator, lineage resolver, and results table all read the
literal field names from these classes — if a rename lands, the
`pipeline_state` JSONB shape shifts silently. This test is the tripwire.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError


def _valid_flagged_order() -> dict[str, Any]:
    return {
        "order_id": "OC-2025-42",
        "flag_codes": ["VAGUE_DESCRIPTION"],
        "reasoning": "description reads 'servicios varios'",
        "confidence": 0.8,
    }


def _valid_order_analysis() -> dict[str, Any]:
    return {
        "supplier_rut": "76.000.001-K",
        "fiscal_year": 2025,
        "total_orders_reviewed": 17,
        "flagged": [_valid_flagged_order()],
    }


def _valid_person() -> dict[str, Any]:
    return {
        "rut": "11.111.111-1",
        "name": "Jane Doe",
        "role": "beneficial_owner",
        "ownership_pct": 55.0,
        "hops_from_supplier": 1,
    }


def _valid_family_conflict() -> dict[str, Any]:
    return {
        "employee_rut": "12.345.678-9",
        "employee_name": "John Smith",
        "employee_org": "MINSAL",
        "relationship": "spouse",
        "family_rut": "11.111.111-1",
        "path_description": "owner ↔ spouse ↔ public employee",
    }


def _valid_ubo_report() -> dict[str, Any]:
    return {
        "supplier_rut": "76.000.001-K",
        "status": "resolved",
        "owners": [_valid_person()],
        "family_conflicts": [_valid_family_conflict()],
        "notes": "multi-hop via holding SpA",
    }


def _valid_transfer_mismatch() -> dict[str, Any]:
    return {
        "document_id": "DEV-42",
        "expected_counterpart_rut": "76.000.001-K",
        "actual_counterpart_rut": "77.888.999-K",
        "amount_clp": 10_000_000,
        "transfer_date": "2025-03-14",
    }


def _valid_transfer_report() -> dict[str, Any]:
    return {
        "supplier_rut": "76.000.001-K",
        "fiscal_year": 2025,
        "total_dipres_clp": 20_000_000,
        "matched_counterpart_clp": 10_000_000,
        "mismatches": [_valid_transfer_mismatch()],
        "notes": "one factoring mismatch",
    }


def _valid_council_opinion() -> dict[str, Any]:
    return {
        "personality": "contrarian",
        "persona_name": "Johannes",
        "model": "xai/grok-4.20-reasoning",
        "round": 1,
        "severity": "HIGH",
        "reasoning": "The data contradicts the popular narrative...",
        "dissent_summary": None,
    }


def _valid_council_verdict() -> dict[str, Any]:
    return {
        "opinions": [_valid_council_opinion()],
        "aggregate_severity": "HIGH",
        "aggregation_rule": "median_of_round_2_with_critical_floor",
    }


def _valid_evidence_ref() -> dict[str, Any]:
    return {
        "kind": "council_opinion",
        "stage": "council",
        "locator": "pipeline_state[job=42, stage=council].opinions[5].reasoning",
    }


def _valid_provider_profile() -> dict[str, Any]:
    return {
        "supplier_rut": "76.000.001-K",
        "supplier_name": "Ejemplo SpA",
        "fiscal_year": 2025,
        "aggregate_severity": "HIGH",
        "narrative": "Se detectaron transferencias a contraparte no autorizada.",
        "evidence_refs": [_valid_evidence_ref()],
        "recommended_actions": ["Revisar facturas 42 y 43"],
    }


def _valid_supplier_rut_resolution() -> dict[str, Any]:
    return {
        "resolved_rut": "76.000.001-K",
        "confidence": 0.85,
        "method": "dq_exact",
        "candidates_considered": 1,
    }


def _valid_provider_meta() -> dict[str, Any]:
    return {
        "supplier_rut": "76.000.001-K",
        "supplier_name": "Ejemplo SpA",
        "fiscal_year": 2025,
        "total_spend_clp": 250_000_000,
    }


ROUND_TRIP_CASES: list[tuple[str, dict[str, Any], str]] = [
    ("FlaggedOrder", _valid_flagged_order(), "order_id"),
    ("OrderAnalysis", _valid_order_analysis(), "supplier_rut"),
    ("Person", _valid_person(), "rut"),
    ("FamilyConflict", _valid_family_conflict(), "employee_rut"),
    ("UboReport", _valid_ubo_report(), "supplier_rut"),
    ("TransferMismatch", _valid_transfer_mismatch(), "document_id"),
    ("TransferReport", _valid_transfer_report(), "supplier_rut"),
    ("CouncilOpinion", _valid_council_opinion(), "personality"),
    ("CouncilVerdict", _valid_council_verdict(), "opinions"),
    ("EvidenceRef", _valid_evidence_ref(), "locator"),
    ("ProviderProfile", _valid_provider_profile(), "supplier_rut"),
    ("SupplierRutResolution", _valid_supplier_rut_resolution(), "method"),
    ("ProviderMeta", _valid_provider_meta(), "supplier_rut"),
]


@pytest.mark.parametrize("model_name,valid,required_field", ROUND_TRIP_CASES)
def test_model_round_trip(model_name: str, valid: dict[str, Any], required_field: str) -> None:
    from audit_agents import schemas

    cls = getattr(schemas, model_name)
    obj = cls(**valid)
    dumped = obj.model_dump()
    rebuilt = cls(**dumped)
    # model_dump preserves every field so equality holds.
    assert rebuilt == obj


@pytest.mark.parametrize("model_name,valid,required_field", ROUND_TRIP_CASES)
def test_model_rejects_missing_required(
    model_name: str, valid: dict[str, Any], required_field: str
) -> None:
    from audit_agents import schemas

    cls = getattr(schemas, model_name)
    broken = dict(valid)
    broken.pop(required_field, None)
    with pytest.raises(ValidationError):
        cls(**broken)


# Models that reach an LLM boundary must reject unknown keys so a
# hallucinated field in the JSON output fails fast rather than being
# silently dropped. Structured-output enforcement depends on this.
EXTRA_FORBID_MODELS = (
    "OrderAnalysis",
    "UboReport",
    "TransferReport",
    "CouncilOpinion",
    "CouncilVerdict",
    "ProviderProfile",
)


@pytest.mark.parametrize("model_name", EXTRA_FORBID_MODELS)
def test_extra_forbid_on_llm_boundary_models(model_name: str) -> None:
    from audit_agents import schemas

    cls = getattr(schemas, model_name)
    # Find the first valid case for this model.
    valid = next(v for name, v, _ in ROUND_TRIP_CASES if name == model_name)
    bogus = dict(valid)
    bogus["not_a_real_field_12345"] = "surprise"
    with pytest.raises(ValidationError):
        cls(**bogus)


def test_council_opinion_round_number_is_1_or_2() -> None:
    """`round` is 1 or 2 only."""
    from audit_agents.schemas import CouncilOpinion

    for rnd in (1, 2):
        d = _valid_council_opinion()
        d["round"] = rnd
        CouncilOpinion(**d)

    for bad in (0, 3, -1):
        d = _valid_council_opinion()
        d["round"] = bad
        with pytest.raises(ValidationError):
            CouncilOpinion(**d)


def test_council_opinion_personality_enum() -> None:
    """personality ∈ {contrarian, multiperspective, strategic}."""
    from audit_agents.schemas import CouncilOpinion

    for name in ("contrarian", "multiperspective", "strategic"):
        d = _valid_council_opinion()
        d["personality"] = name
        CouncilOpinion(**d)

    d = _valid_council_opinion()
    d["personality"] = "nihilist"
    with pytest.raises(ValidationError):
        CouncilOpinion(**d)
