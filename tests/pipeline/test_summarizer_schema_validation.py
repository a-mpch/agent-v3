"""Fix 3 — summarizer stage validates supplier_rut / fiscal_year
against the job descriptor and retries once if the LLM drifted.

Even if the LLM stubbornly drifts on the retry, the structured fields
are force-overwritten from `job.supplier_rut` / `job.fiscal_year` via
`profile.model_copy(update=...)` — defensive guarantee.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import asyncpg

from audit_agents.schemas import (
    CouncilOpinion,
    OrderAnalysis,
    ProviderProfile,
    Severity,
    TransferReport,
    UboReport,
)

_JOB_SUPPLIER_RUT = "10000001-6"
_JOB_FISCAL_YEAR = 2025


def _upstream_canned() -> dict[str, Any]:
    """Canned outputs for the non-summarizer stages (all correct)."""
    return {
        "order_analyzer": OrderAnalysis(
            supplier_rut=_JOB_SUPPLIER_RUT,
            fiscal_year=_JOB_FISCAL_YEAR,
            total_orders_reviewed=5,
            flagged=[],
        ),
        "ubo_researcher": UboReport(
            supplier_rut=_JOB_SUPPLIER_RUT,
            status="resolved",
            owners=[],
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
            reasoning="r",
        ),
        "council_multiperspective": CouncilOpinion(
            personality="multiperspective",
            persona_name="Alex Rivera",
            model="stub",
            round=1,
            severity=Severity.LOW,
            reasoning="r",
        ),
        "council_strategic": CouncilOpinion(
            personality="strategic",
            persona_name="Ava Sterling",
            model="stub",
            round=1,
            severity=Severity.LOW,
            reasoning="r",
        ),
    }


class _FakeRunResult:
    def __init__(self, output: Any) -> None:
        self.final_output = output


async def test_summarizer_retries_on_wrong_supplier_rut(audit_agents_dsn: str) -> None:
    """Summarizer drifts on supplier_rut first → pipeline emits corrective
    retry → second attempt returns correct value → persisted profile is clean.
    """
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _upstream_canned()

    call_counts: dict[str, int] = {}
    summarizer_seq_rut = ["76543210-3", _JOB_SUPPLIER_RUT]  # first drift, then correct

    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        name = agent.name
        call_counts[name] = call_counts.get(name, 0) + 1
        if name == "summarizer":
            idx = min(call_counts[name] - 1, len(summarizer_seq_rut) - 1)
            return _FakeRunResult(
                ProviderProfile(
                    supplier_rut=summarizer_seq_rut[idx],
                    supplier_name="Proveedor",
                    fiscal_year=_JOB_FISCAL_YEAR,
                    aggregate_severity=Severity.LOW,
                    narrative="Narrativa sin RUTs embebidos.",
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

        # Retry happened: summarizer called twice.
        assert call_counts["summarizer"] == 2, (
            f"expected 2 summarizer calls (first drift + corrective retry), "
            f"got {call_counts.get('summarizer', 0)}"
        )

        # Final persisted profile has the correct supplier_rut.
        import json as _json

        summ_row = await conn.fetchrow(
            "SELECT output_json FROM pipeline_state "
            "WHERE job_id = $1 AND stage_name = 'summarizer'",
            job_id,
        )
        out = summ_row["output_json"]  # type: ignore[index]
        if isinstance(out, str):
            out = _json.loads(out)
        assert out["supplier_rut"] == _JOB_SUPPLIER_RUT
        assert out["fiscal_year"] == _JOB_FISCAL_YEAR
    finally:
        await conn.close()


async def test_summarizer_retry_still_drifts_force_overwrite_kicks_in(
    audit_agents_dsn: str,
) -> None:
    """Even when the LLM drifts on BOTH attempts, the persisted fields are
    force-overwritten from the job descriptor via `model_copy(update=...)`.
    Defensive guarantee (last line of the Fix 3 trifecta).
    """
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _upstream_canned()

    call_counts: dict[str, int] = {}
    drifted_rut = "76543210-3"
    drifted_year = 1999

    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        name = agent.name
        call_counts[name] = call_counts.get(name, 0) + 1
        if name == "summarizer":
            # Both attempts drift — force-overwrite must rescue the output.
            return _FakeRunResult(
                ProviderProfile(
                    supplier_rut=drifted_rut,
                    supplier_name="Proveedor",
                    fiscal_year=drifted_year,
                    aggregate_severity=Severity.LOW,
                    narrative="Sin RUTs.",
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
        # Retry happened.
        assert call_counts["summarizer"] == 2

        # Despite persistent drift, persisted output has job-correct fields.
        import json as _json

        summ_row = await conn.fetchrow(
            "SELECT output_json FROM pipeline_state "
            "WHERE job_id = $1 AND stage_name = 'summarizer'",
            job_id,
        )
        out = summ_row["output_json"]  # type: ignore[index]
        if isinstance(out, str):
            out = _json.loads(out)
        assert out["supplier_rut"] == _JOB_SUPPLIER_RUT, (
            "force-overwrite must rescue supplier_rut even after retry drift"
        )
        assert out["fiscal_year"] == _JOB_FISCAL_YEAR, (
            "force-overwrite must rescue fiscal_year even after retry drift"
        )
    finally:
        await conn.close()


async def test_summarizer_no_retry_when_first_attempt_is_clean(
    audit_agents_dsn: str,
) -> None:
    """Fast path: the LLM returns a correct profile first try → no retry call."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _upstream_canned()

    call_counts: dict[str, int] = {}

    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        name = agent.name
        call_counts[name] = call_counts.get(name, 0) + 1
        if name == "summarizer":
            return _FakeRunResult(
                ProviderProfile(
                    supplier_rut=_JOB_SUPPLIER_RUT,
                    supplier_name="Proveedor",
                    fiscal_year=_JOB_FISCAL_YEAR,
                    aggregate_severity=Severity.LOW,
                    narrative="Narrativa limpia.",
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
        # Fast path: only 1 summarizer call.
        assert call_counts["summarizer"] == 1, (
            f"expected 1 summarizer call (clean first attempt), "
            f"got {call_counts.get('summarizer', 0)}"
        )
    finally:
        await conn.close()
