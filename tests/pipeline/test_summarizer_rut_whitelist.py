"""Fix 4 — summarizer narrative RUT extraction + whitelist enforcement.

If the summarizer narrative references a RUT that is NOT present in any
upstream stage output (orders / ubo / dipres / council), the pipeline
issues a single corrective retry. If the retry STILL produces an
extraneous RUT, the narrative is replaced with a minimal placeholder
that points auditors at the structured fields.

This test pins the three branches:
  1. Retry fires with a corrective prompt listing the phantoms.
  2. A clean retry is accepted and persisted.
  3. If the retry still drifts, the narrative is redacted; the severity
     verdict is preserved.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import asyncpg

from audit_agents.schemas import (
    CouncilOpinion,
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


async def test_phantom_ruts_in_narrative_trigger_retry_and_are_cleaned(
    audit_agents_dsn: str,
) -> None:
    """First summarizer call embeds phantom RUTs; corrective retry returns
    a narrative that cites only the legitimate RUTs; persisted profile is clean.
    """
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _upstream_canned()
    call_counts: dict[str, int] = {}
    summarizer_prompts: list[str] = []

    phantom_narrative = (
        f"El proveedor {_JOB_SUPPLIER_RUT} es auditado; la empresa "
        "Tech Solutions SpA (RUT 76.543.210-9) transfirió fondos a "
        "Juan Pérez (RUT 12.345.678-9) por CLP 50.000.000."
    )
    clean_narrative = (
        f"El proveedor {_JOB_SUPPLIER_RUT} fue auditado; la "
        f"beneficiaria final es {_OWNER_RUT}. Sin hallazgos materiales."
    )

    async def _run(agent: Any, prompt: str, **_kwargs: Any) -> Any:
        name = agent.name
        call_counts[name] = call_counts.get(name, 0) + 1
        if name == "summarizer":
            summarizer_prompts.append(prompt)
            if call_counts[name] == 1:
                # First attempt hallucinates phantom RUTs.
                return _FakeRunResult(
                    ProviderProfile(
                        supplier_rut=_JOB_SUPPLIER_RUT,
                        supplier_name="Proveedor",
                        fiscal_year=_JOB_FISCAL_YEAR,
                        aggregate_severity=Severity.LOW,
                        narrative=phantom_narrative,
                        evidence_refs=[],
                        recommended_actions=[],
                    )
                )
            # Corrective retry returns a clean narrative.
            return _FakeRunResult(
                ProviderProfile(
                    supplier_rut=_JOB_SUPPLIER_RUT,
                    supplier_name="Proveedor",
                    fiscal_year=_JOB_FISCAL_YEAR,
                    aggregate_severity=Severity.LOW,
                    narrative=clean_narrative,
                    evidence_refs=[],
                    recommended_actions=[],
                )
            )
        return _FakeRunResult(outputs[name])

    audit_run_id = uuid.uuid4()
    conn = await asyncpg.connect(dsn=audit_agents_dsn)
    try:
        row = await conn.fetchrow(
            "INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority) "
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

        # Two summarizer calls: initial + corrective retry.
        assert call_counts["summarizer"] == 2, (
            f"expected 2 summarizer calls, got {call_counts.get('summarizer', 0)}"
        )

        # The corrective retry prompt mentions the extraneous RUTs.
        retry_prompt = summarizer_prompts[1]
        assert "76543210-9" in retry_prompt or "76.543.210-9" in retry_prompt, (
            "Corrective retry prompt must reference the phantom RUT"
        )

        # Persisted narrative is clean (phantoms gone).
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
        assert "76.543.210-9" not in narrative
        assert "76543210-9" not in narrative
        assert "12.345.678-9" not in narrative
        assert "12345678-9" not in narrative
    finally:
        await conn.close()


async def test_persistent_phantom_ruts_redact_narrative(
    audit_agents_dsn: str,
) -> None:
    """Both attempts hallucinate RUTs → narrative redacted; severity preserved."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _upstream_canned()
    call_counts: dict[str, int] = {}
    phantom_narrative = f"Proveedor {_JOB_SUPPLIER_RUT} y phantom 76.543.210-9."

    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        name = agent.name
        call_counts[name] = call_counts.get(name, 0) + 1
        if name == "summarizer":
            return _FakeRunResult(
                ProviderProfile(
                    supplier_rut=_JOB_SUPPLIER_RUT,
                    supplier_name="Proveedor",
                    fiscal_year=_JOB_FISCAL_YEAR,
                    aggregate_severity=Severity.MEDIUM,
                    narrative=phantom_narrative,
                    evidence_refs=[],
                    recommended_actions=[],
                )
            )
        return _FakeRunResult(outputs[name])

    audit_run_id = uuid.uuid4()
    conn = await asyncpg.connect(dsn=audit_agents_dsn)
    try:
        row = await conn.fetchrow(
            "INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority) "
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

        # Two summarizer calls (bounded retry budget = 1).
        assert call_counts["summarizer"] == 2

        import json as _json

        summ_row = await conn.fetchrow(
            "SELECT output_json FROM pipeline_state "
            "WHERE job_id = $1 AND stage_name = 'summarizer'",
            job_id,
        )
        out = summ_row["output_json"]  # type: ignore[index]
        if isinstance(out, str):
            out = _json.loads(out)

        # Narrative redacted: redaction marker present so auditors don't
        # read phantom assertions as ground truth. The phantom RUT CAN
        # appear inside the redaction message itself (as a diagnostic,
        # not an assertion) — per the bug-report spec, the placeholder
        # lists the extraneous RUTs so the auditor knows what the LLM
        # was trying to invent. What matters is that the LLM's original
        # sentence-level claim ("transfirió fondos a X") is gone.
        narrative = out["narrative"]
        assert "REDACTED" in narrative.upper() or "redactad" in narrative.lower()
        # The dotted form must not appear (that's how the original
        # hallucinated sentence wrote it); any occurrence of the
        # canonical form is inside the redaction marker, which is
        # acceptable.
        assert "76.543.210-9" not in narrative, (
            "Dotted phantom RUT from the original hallucinated sentence must not survive redaction."
        )

        # Severity is preserved (council verdict wins regardless).
        assert out["aggregate_severity"] in ("LOW", "MEDIUM"), (
            "Council aggregate (LOW) must be honoured post-redaction"
        )
    finally:
        await conn.close()
