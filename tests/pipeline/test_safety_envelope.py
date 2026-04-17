"""Safety envelope on summarizer output.

Two-feature safety layer applied at summarizer-stage output time:

1. **AI-draft marker** — every persisted narrative is prepended with a
   Spanish disclaimer so downstream readers (auditors, API consumers)
   cannot mistake it for human-authored prose.
2. **Refused-output mode** — when the council reached `UNDETERMINED`
   or fewer than 2 round-2 opinions landed a real severity, the
   narrative is replaced with a deterministic refusal string. The
   structured fields (supplier_rut, fiscal_year, aggregate_severity,
   audit_run_id) stay correct; only the prose is overridden so the
   LLM can't volunteer speculative allegations about real companies.

Confidence proxy (deterministic, no tunable thresholds):
    sufficient_evidence := aggregate != UNDETERMINED
                           AND  len([op for op in opinions
                                     if op.round == 2
                                     and op.severity != UNDETERMINED]) >= 2

"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import asyncpg

from audit_agents.schemas import (
    CouncilOpinion,
    CouncilVerdict,
    OrderAnalysis,
    Person,
    ProviderProfile,
    Severity,
    TransferReport,
    UboReport,
)

_JOB_SUPPLIER_RUT = "10000001-6"
_JOB_FISCAL_YEAR = 2025
_OWNER_RUT = "15000002-5"


# ---------------------------------------------------------------------------
# Helpers — build a CouncilVerdict with a configurable mix of round-1/round-2 opinions.
# ---------------------------------------------------------------------------


def _opinion(
    *,
    personality: str,
    rnd: int,
    severity: Severity,
) -> CouncilOpinion:
    names = {
        "contrarian": "Johannes",
        "multiperspective": "Alex Rivera",
        "strategic": "Ava Sterling",
    }
    return CouncilOpinion(
        personality=personality,  # type: ignore[arg-type]
        persona_name=names[personality],
        model="stub",
        round=rnd,
        severity=severity,
        reasoning="test",
    )


def _verdict(
    *,
    aggregate: Severity,
    r1: tuple[Severity, Severity, Severity],
    r2: tuple[Severity, Severity, Severity],
) -> CouncilVerdict:
    """Three personas x two rounds; caller picks severities per slot."""
    personas = ("contrarian", "multiperspective", "strategic")
    ops: list[CouncilOpinion] = []
    for p, sev in zip(personas, r1, strict=True):
        ops.append(_opinion(personality=p, rnd=1, severity=sev))
    for p, sev in zip(personas, r2, strict=True):
        ops.append(_opinion(personality=p, rnd=2, severity=sev))
    return CouncilVerdict(
        opinions=ops,
        aggregate_severity=aggregate,
        aggregation_rule="median_of_round_2_with_critical_floor",
    )


def _profile(narrative: str, severity: Severity = Severity.LOW) -> ProviderProfile:
    return ProviderProfile(
        supplier_rut=_JOB_SUPPLIER_RUT,
        supplier_name="Proveedor Uno SpA",
        fiscal_year=_JOB_FISCAL_YEAR,
        aggregate_severity=severity,
        narrative=narrative,
        evidence_refs=[],
        recommended_actions=[],
    )


# ---------------------------------------------------------------------------
# Unit tests — has_sufficient_evidence
# ---------------------------------------------------------------------------


def test_sufficient_evidence_true_with_2_of_3_valid_r2() -> None:
    """2 valid round-2 opinions + 1 UNDETERMINED, aggregate MEDIUM → True."""
    from audit_agents.pipeline.safety import has_sufficient_evidence

    v = _verdict(
        aggregate=Severity.MEDIUM,
        r1=(Severity.MEDIUM, Severity.MEDIUM, Severity.MEDIUM),
        r2=(Severity.MEDIUM, Severity.MEDIUM, Severity.UNDETERMINED),
    )
    assert has_sufficient_evidence(v) is True


def test_sufficient_evidence_false_when_aggregate_undetermined() -> None:
    """Aggregate UNDETERMINED → False regardless of opinion count."""
    from audit_agents.pipeline.safety import has_sufficient_evidence

    v = _verdict(
        aggregate=Severity.UNDETERMINED,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.LOW, Severity.LOW, Severity.LOW),
    )
    assert has_sufficient_evidence(v) is False


def test_sufficient_evidence_false_when_fewer_than_min_valid_r2() -> None:
    """1 valid round-2 opinion + 2 UNDETERMINED → False."""
    from audit_agents.pipeline.safety import has_sufficient_evidence

    v = _verdict(
        aggregate=Severity.LOW,  # council still emitted *something*
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.LOW, Severity.UNDETERMINED, Severity.UNDETERMINED),
    )
    assert has_sufficient_evidence(v) is False


def test_sufficient_evidence_only_counts_round_2() -> None:
    """3 valid round-1 opinions + 0 valid round-2 opinions → False."""
    from audit_agents.pipeline.safety import has_sufficient_evidence

    v = _verdict(
        aggregate=Severity.LOW,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.UNDETERMINED, Severity.UNDETERMINED, Severity.UNDETERMINED),
    )
    assert has_sufficient_evidence(v) is False


# ---------------------------------------------------------------------------
# Unit tests — apply_safety_envelope
# ---------------------------------------------------------------------------


def test_envelope_prepends_ai_draft_marker_to_narrative() -> None:
    """Normal profile in, marker prepended, original narrative preserved."""
    from audit_agents.pipeline.safety import AI_DRAFT_MARKER_ES, apply_safety_envelope

    v = _verdict(
        aggregate=Severity.LOW,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.LOW, Severity.LOW, Severity.LOW),
    )
    p = _profile("El proveedor fue auditado. Sin hallazgos.")
    out = apply_safety_envelope(p, v)
    assert out.narrative.startswith(AI_DRAFT_MARKER_ES)
    assert "El proveedor fue auditado. Sin hallazgos." in out.narrative


def test_envelope_replaces_narrative_on_low_evidence() -> None:
    """UNDETERMINED verdict → narrative becomes marker + REFUSED_OUTPUT_ES."""
    from audit_agents.pipeline.safety import (
        AI_DRAFT_MARKER_ES,
        REFUSED_OUTPUT_ES,
        apply_safety_envelope,
    )

    v = _verdict(
        aggregate=Severity.UNDETERMINED,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.UNDETERMINED, Severity.UNDETERMINED, Severity.UNDETERMINED),
    )
    p = _profile("Narrativa original que sería reemplazada.")
    out = apply_safety_envelope(p, v)
    assert out.narrative.startswith(AI_DRAFT_MARKER_ES)
    assert REFUSED_OUTPUT_ES in out.narrative
    assert "Narrativa original que sería reemplazada." not in out.narrative


def test_envelope_preserves_structured_fields() -> None:
    """supplier_rut, fiscal_year, aggregate_severity, supplier_name all unchanged."""
    from audit_agents.pipeline.safety import apply_safety_envelope

    v = _verdict(
        aggregate=Severity.HIGH,
        r1=(Severity.HIGH, Severity.HIGH, Severity.HIGH),
        r2=(Severity.HIGH, Severity.HIGH, Severity.HIGH),
    )
    p = _profile("cualquier narrativa", severity=Severity.HIGH)
    out = apply_safety_envelope(p, v)
    assert out.supplier_rut == p.supplier_rut
    assert out.fiscal_year == p.fiscal_year
    assert out.aggregate_severity == p.aggregate_severity
    assert out.supplier_name == p.supplier_name
    assert out.evidence_refs == p.evidence_refs
    assert out.recommended_actions == p.recommended_actions


def test_envelope_refuses_even_if_summarizer_wrote_speculation() -> None:
    """UNDETERMINED + speculative prose → refusal (speculation dropped)."""
    from audit_agents.pipeline.safety import (
        AI_DRAFT_MARKER_ES,
        REFUSED_OUTPUT_ES,
        apply_safety_envelope,
    )

    v = _verdict(
        aggregate=Severity.UNDETERMINED,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.UNDETERMINED, Severity.LOW, Severity.UNDETERMINED),
    )
    p = _profile("El proveedor claramente es culpable de fraude.")
    out = apply_safety_envelope(p, v)
    assert out.narrative.startswith(AI_DRAFT_MARKER_ES)
    assert REFUSED_OUTPUT_ES in out.narrative
    # Speculation is not carried through.
    assert "claramente es culpable" not in out.narrative
    assert "fraude" not in out.narrative


def test_envelope_is_pure() -> None:
    """Calling twice returns new objects each time; originals untouched."""
    from audit_agents.pipeline.safety import apply_safety_envelope

    v = _verdict(
        aggregate=Severity.LOW,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.LOW, Severity.LOW, Severity.LOW),
    )
    original_narrative = "Narrativa original — no debe mutarse."
    p = _profile(original_narrative)

    out1 = apply_safety_envelope(p, v)
    out2 = apply_safety_envelope(p, v)

    # New object each call.
    assert out1 is not out2
    assert out1 is not p
    # Original untouched.
    assert p.narrative == original_narrative
    # Both outputs equal.
    assert out1.narrative == out2.narrative


def test_apply_envelope_is_idempotent() -> None:
    """M4 — applying the envelope to an already-enveloped profile is a no-op.

    If a caller pipelines the envelope twice (ex: a retry that replays
    the summarizer output through the safety stage), we must NOT
    double-stamp the AI-draft marker. The post-fix helper checks
    whether ``profile.narrative`` already starts with ``AI_DRAFT_MARKER_ES``
    and short-circuits.
    """
    from audit_agents.pipeline.safety import AI_DRAFT_MARKER_ES, apply_safety_envelope

    v = _verdict(
        aggregate=Severity.LOW,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.LOW, Severity.LOW, Severity.LOW),
    )
    p = _profile("Sin hallazgos materiales.")

    once = apply_safety_envelope(p, v)
    twice = apply_safety_envelope(once, v)

    # Marker appears exactly once, not twice.
    assert once.narrative.count(AI_DRAFT_MARKER_ES) == 1
    assert twice.narrative.count(AI_DRAFT_MARKER_ES) == 1
    # And the final narrative stays stable.
    assert twice.narrative == once.narrative


def test_refused_output_increments_counter() -> None:
    """M7 — each refused-output replacement increments the metric counter.

    Operators need to alert when the council refuses too often (a
    reliability signal). The counter ``audit_agents_safety_refused_total``
    increments once per ``apply_safety_envelope`` call that hits the
    refusal branch.
    """
    from audit_agents.obs.metrics import get_metric_value
    from audit_agents.pipeline.safety import apply_safety_envelope

    before = get_metric_value("audit_agents_safety_refused_total")

    v = _verdict(
        aggregate=Severity.UNDETERMINED,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.UNDETERMINED, Severity.UNDETERMINED, Severity.UNDETERMINED),
    )
    p = _profile("Narrativa especulativa que será reemplazada.")
    apply_safety_envelope(p, v)

    after = get_metric_value("audit_agents_safety_refused_total")
    assert after == before + 1


def test_refused_counter_does_not_increment_on_successful_envelope() -> None:
    """Counter only fires on the refusal branch, not the normal path."""
    from audit_agents.obs.metrics import get_metric_value
    from audit_agents.pipeline.safety import apply_safety_envelope

    before = get_metric_value("audit_agents_safety_refused_total")

    v = _verdict(
        aggregate=Severity.LOW,
        r1=(Severity.LOW, Severity.LOW, Severity.LOW),
        r2=(Severity.LOW, Severity.LOW, Severity.LOW),
    )
    p = _profile("Narrativa normal.")
    apply_safety_envelope(p, v)

    assert get_metric_value("audit_agents_safety_refused_total") == before


# ---------------------------------------------------------------------------
# Integration — envelope applied before checkpoint in _stage_summarizer.
# ---------------------------------------------------------------------------


def _upstream_canned() -> dict[str, Any]:
    return {
        "order_analyzer": OrderAnalysis(
            supplier_rut=_JOB_SUPPLIER_RUT,
            fiscal_year=_JOB_FISCAL_YEAR,
            total_orders_reviewed=3,
            flagged=[],
        ),
        "ubo_researcher": UboReport(
            supplier_rut=_JOB_SUPPLIER_RUT,
            status="resolved",
            owners=[
                Person(
                    rut=_OWNER_RUT,
                    name="María",
                    role="beneficial_owner",
                    ownership_pct=100.0,
                    hops_from_supplier=1,
                )
            ],
            family_conflicts=[],
            notes="",
        ),
        "dipres_xref": TransferReport(
            supplier_rut=_JOB_SUPPLIER_RUT,
            fiscal_year=_JOB_FISCAL_YEAR,
            total_dipres_clp=0,
            matched_counterpart_clp=0,
            mismatches=[],
            notes="",
        ),
        "council_contrarian": CouncilOpinion(
            personality="contrarian",
            persona_name="Johannes",
            model="stub",
            round=1,
            severity=Severity.LOW,
            reasoning="sin hallazgos",
        ),
        "council_multiperspective": CouncilOpinion(
            personality="multiperspective",
            persona_name="Alex Rivera",
            model="stub",
            round=1,
            severity=Severity.LOW,
            reasoning="sin hallazgos",
        ),
        "council_strategic": CouncilOpinion(
            personality="strategic",
            persona_name="Ava Sterling",
            model="stub",
            round=1,
            severity=Severity.LOW,
            reasoning="sin hallazgos",
        ),
    }


class _FakeRunResult:
    def __init__(self, output: Any) -> None:
        self.final_output = output


async def test_stage_summarizer_applies_envelope_before_checkpoint(
    audit_agents_dsn: str,
) -> None:
    """Integration — the persisted pipeline_state row has the marker prefixed.

    Drive the full pipeline with a mocked `run_agent` that returns a
    plain narrative; assert the `pipeline_state.output_json.narrative`
    starts with the AI-draft marker. All council opinions land
    at LOW, so the envelope keeps the original narrative (marker only,
    no refusal).
    """
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.pipeline.safety import AI_DRAFT_MARKER_ES
    from audit_agents.schemas import ProviderJob

    outputs = _upstream_canned()

    narrative_in = (
        f"El proveedor {_JOB_SUPPLIER_RUT} fue auditado; la "
        f"beneficiaria final es {_OWNER_RUT}. Sin hallazgos materiales."
    )

    async def _run(agent: Any, prompt: str, **_kwargs: Any) -> Any:
        name = agent.name
        if name == "summarizer":
            return _FakeRunResult(
                ProviderProfile(
                    supplier_rut=_JOB_SUPPLIER_RUT,
                    supplier_name="Proveedor",
                    fiscal_year=_JOB_FISCAL_YEAR,
                    aggregate_severity=Severity.LOW,
                    narrative=narrative_in,
                    evidence_refs=[],
                    recommended_actions=[],
                )
            )
        return _FakeRunResult(outputs[name])

    audit_run_id = uuid.uuid4()
    conn = await asyncpg.connect(dsn=audit_agents_dsn)
    try:
        row = await conn.fetchrow(
            "INSERT INTO provider_jobs "
            "(audit_run_id, supplier_rut, fiscal_year, priority) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            audit_run_id,
            _JOB_SUPPLIER_RUT,
            _JOB_FISCAL_YEAR,
            5,
        )
        job_id = row["id"]  # type: ignore[index]
        job = ProviderJob(
            job_id=job_id,
            supplier_rut=_JOB_SUPPLIER_RUT,
            fiscal_year=_JOB_FISCAL_YEAR,
            audit_run_id=audit_run_id,
            priority=5,
        )
        await run_provider_pipeline(
            toolbox=None,
            job=job,
            cap_usd=Decimal("5.00"),
            db=conn,
            run_agent=_run,
        )

        import json as _json

        summ_row = await conn.fetchrow(
            "SELECT output_json FROM pipeline_state "
            "WHERE job_id = $1 AND stage_name = 'summarizer'",
            job_id,
        )
        out = summ_row["output_json"]  # type: ignore[index]
        if isinstance(out, str):
            out = _json.loads(out)

        narrative = out["narrative"]
        assert narrative.startswith(AI_DRAFT_MARKER_ES), (
            f"narrative must start with AI draft marker; got: {narrative[:80]!r}"
        )
        # The original narrative content still present (sufficient evidence).
        assert "Sin hallazgos materiales." in narrative

        # Structured fields intact.
        assert out["supplier_rut"] == _JOB_SUPPLIER_RUT
        assert out["fiscal_year"] == _JOB_FISCAL_YEAR
    finally:
        await conn.close()
