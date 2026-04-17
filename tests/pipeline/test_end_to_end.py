"""End-to-end single-provider pipeline tests.

Asserts the five-stage pipeline (order_analyzer → ubo_researcher →
dipres_xref → council → summarizer) writes exactly one `audit_results`
row and exactly five `pipeline_state` rows (one per stage) against
deterministic LLM mocks.

Re-running the same pipeline is an UPSERT: the row count
stays at 5 (no duplicates), and `aggregate_severity` is reproducible.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import asyncpg
import pytest

from audit_agents.schemas import (
    CouncilOpinion,
    OrderAnalysis,
    ProviderProfile,
    Severity,
    TransferReport,
    UboReport,
)

# ---------------------------------------------------------------------------
# Deterministic canned outputs, one per agent role. Keyed by the agent
# factory's `Agent.name` attribute so the mock Runner dispatches correctly.
# ---------------------------------------------------------------------------


def _canned_outputs() -> dict[str, Any]:
    order_analysis = OrderAnalysis(
        supplier_rut="11111111-1",
        fiscal_year=2025,
        total_orders_reviewed=12,
        flagged=[],
    )
    ubo_report = UboReport(
        supplier_rut="11111111-1",
        status="resolved",
        owners=[],
        family_conflicts=[],
        notes="no UBO concerns",
    )
    transfer_report = TransferReport(
        supplier_rut="11111111-1",
        fiscal_year=2025,
        total_dipres_clp=0,
        matched_counterpart_clp=0,
        mismatches=[],
        notes="no transfers",
    )
    council_op = CouncilOpinion(
        personality="contrarian",
        persona_name="Johannes",
        model="litellm/xai/grok-4.20-reasoning",
        round=1,
        severity=Severity.LOW,
        reasoning="no material red flags",
    )
    profile = ProviderProfile(
        supplier_rut="11111111-1",
        supplier_name="Proveedor Uno SpA",
        fiscal_year=2025,
        aggregate_severity=Severity.LOW,
        narrative="Sin hallazgos materiales.",
        evidence_refs=[],
        recommended_actions=[],
    )
    return {
        "order_analyzer": order_analysis,
        "ubo_researcher": ubo_report,
        "dipres_xref": transfer_report,
        "council_contrarian": council_op,
        "council_multiperspective": council_op.model_copy(
            update={"personality": "multiperspective", "persona_name": "Alex Rivera"}
        ),
        "council_strategic": council_op.model_copy(
            update={"personality": "strategic", "persona_name": "Ava Sterling"}
        ),
        "summarizer": profile,
    }


def _make_mock_runner(outputs: dict[str, Any]) -> Any:
    """Build a mock `Runner.run` that dispatches by `agent.name`."""

    class _FakeRunResult:
        def __init__(self, output: Any) -> None:
            self.final_output = output

    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        out = outputs[agent.name]
        # Council agents may be invoked twice (round 1 + round 2); the mock
        # returns the same canned opinion each time, letting the orchestrator
        # re-tag `round` via `model_copy`.
        return _FakeRunResult(out)

    return _run


async def test_end_to_end_writes_one_audit_and_five_stage_rows(
    audit_agents_dsn: str,
) -> None:
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    audit_run_id = uuid.uuid4()
    conn = await asyncpg.connect(dsn=audit_agents_dsn)
    try:
        row = await conn.fetchrow(
            "INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            audit_run_id,
            "11111111-1",
            2025,
            5,
        )
        job_id: int = row["id"]  # type: ignore[index]

        job = ProviderJob(
            job_id=job_id,
            supplier_rut="11111111-1",
            fiscal_year=2025,
            audit_run_id=audit_run_id,
            priority=5,
        )

        result = await run_provider_pipeline(
            toolbox=None,  # Phase-6 test mocks every Runner.run — toolbox unused.
            job=job,
            cap_usd=Decimal("1.50"),
            db=conn,
            run_agent=_make_mock_runner(_canned_outputs()),
        )

        # One audit_results row.
        audit_rows = await conn.fetch(
            "SELECT * FROM audit_results WHERE supplier_rut = $1 AND fiscal_year = $2",
            "11111111-1",
            2025,
        )
        assert len(audit_rows) == 1
        assert audit_rows[0]["aggregate_severity"] != "UNDETERMINED"

        # Exactly five pipeline_state rows, one per stage.
        stage_rows = await conn.fetch(
            "SELECT stage_name FROM pipeline_state WHERE job_id = $1 ORDER BY stage_name",
            job_id,
        )
        stage_names = {r["stage_name"] for r in stage_rows}
        assert stage_names == {"orders", "ubo", "dipres", "council", "summarizer"}
        assert len(stage_rows) == 5

        # Council stage output must have exactly 6 opinions.
        council_row = await conn.fetchrow(
            "SELECT output_json FROM pipeline_state WHERE job_id = $1 AND stage_name = 'council'",
            job_id,
        )
        council_output = council_row["output_json"]  # type: ignore[index]
        import json as _json

        if isinstance(council_output, str):
            council_output = _json.loads(council_output)
        opinions = council_output["opinions"]
        assert len(opinions) == 6

        # Rerun — replay must be an UPSERT (I1): row count unchanged.
        await run_provider_pipeline(
            toolbox=None,
            job=job,
            cap_usd=Decimal("1.50"),
            db=conn,
            run_agent=_make_mock_runner(_canned_outputs()),
        )
        stage_rows_after = await conn.fetch(
            "SELECT stage_name FROM pipeline_state WHERE job_id = $1",
            job_id,
        )
        assert len(stage_rows_after) == 5, "Replay must UPSERT, not duplicate"
        audit_rows_after = await conn.fetch(
            "SELECT * FROM audit_results WHERE supplier_rut = $1 AND fiscal_year = $2",
            "11111111-1",
            2025,
        )
        assert len(audit_rows_after) == 1, "Same audit_run_id → UPSERT audit_results"

        # Severity is stable across replays.
        assert audit_rows_after[0]["aggregate_severity"] == audit_rows[0]["aggregate_severity"]

        # Sanity-check the PipelineResult wrapper.
        assert result.audit_result.supplier_rut == "11111111-1"
        assert result.audit_result.fiscal_year == 2025
        assert result.audit_result.aggregate_severity != Severity.UNDETERMINED
    finally:
        await conn.close()


@pytest.mark.parametrize("run_ix", list(range(5)))
async def test_end_to_end_deterministic_across_five_runs(
    run_ix: int,
    audit_agents_dsn: str,
) -> None:
    """Five consecutive runs yield the same aggregate severity."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    audit_run_id = uuid.uuid4()
    conn = await asyncpg.connect(dsn=audit_agents_dsn)
    try:
        row = await conn.fetchrow(
            "INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            audit_run_id,
            f"2222222{run_ix}-2",
            2025,
            5,
        )
        job_id = row["id"]  # type: ignore[index]

        job = ProviderJob(
            job_id=job_id,
            supplier_rut=f"2222222{run_ix}-2",
            fiscal_year=2025,
            audit_run_id=audit_run_id,
            priority=5,
        )
        result = await run_provider_pipeline(
            toolbox=None,
            job=job,
            cap_usd=Decimal("1.50"),
            db=conn,
            run_agent=_make_mock_runner(_canned_outputs()),
        )
        assert result.audit_result.aggregate_severity == Severity.LOW
    finally:
        await conn.close()
