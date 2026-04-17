"""Cost cap enforcement in the driver.

Cost enforcement lives ONLY in `run_provider_pipeline`. A stage that
reports `dollars=2.00` under `cap_usd=$1.50` halts the pipeline at that
stage boundary and writes a partial `audit_results` row with
`aggregate_severity='UNDETERMINED'` and a populated `note`.

We also assert statically (AST scan) that the summarizer module does
NOT reference `cap_usd` / `dollars` — the cost gate is a driver concern,
not a stage concern.
"""

from __future__ import annotations

import ast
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


def _canned() -> dict[str, Any]:
    return {
        "order_analyzer": OrderAnalysis(
            supplier_rut="33333333-3",
            fiscal_year=2025,
            total_orders_reviewed=5,
            flagged=[],
        ),
        "ubo_researcher": UboReport(
            supplier_rut="33333333-3",
            status="resolved",
            owners=[],
            family_conflicts=[],
            notes="",
        ),
        "dipres_xref": TransferReport(
            supplier_rut="33333333-3",
            fiscal_year=2025,
            total_dipres_clp=0,
            matched_counterpart_clp=0,
            mismatches=[],
            notes="",
        ),
        "council_contrarian": CouncilOpinion(
            personality="contrarian",
            persona_name="Johannes",
            model="litellm/xai/grok-4.20-reasoning",
            round=1,
            severity=Severity.LOW,
            reasoning="r",
        ),
        "council_multiperspective": CouncilOpinion(
            personality="multiperspective",
            persona_name="Alex Rivera",
            model="litellm/xai/grok-4.20-reasoning",
            round=1,
            severity=Severity.LOW,
            reasoning="r",
        ),
        "council_strategic": CouncilOpinion(
            personality="strategic",
            persona_name="Ava Sterling",
            model="litellm/xai/grok-4.20-reasoning",
            round=1,
            severity=Severity.LOW,
            reasoning="r",
        ),
        "summarizer": ProviderProfile(
            supplier_rut="33333333-3",
            supplier_name="X",
            fiscal_year=2025,
            aggregate_severity=Severity.LOW,
            narrative="",
            evidence_refs=[],
            recommended_actions=[],
        ),
    }


async def test_cost_cap_halts_at_stage_boundary(audit_agents_dsn: str) -> None:
    """Stage reports $2.00 under $1.50 cap → pipeline halts, partial row written."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _canned()

    class _FakeRunResult:
        def __init__(self, out: Any, dollars: float) -> None:
            self.final_output = out
            self.dollars = dollars

    # The order_analyzer stage is forced to report $2.00 — breaches the cap
    # after the first stage, so the remaining four stages must NOT run.
    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        out = outputs[agent.name]
        dollars = 2.00 if agent.name == "order_analyzer" else 0.10
        return _FakeRunResult(out, dollars)

    audit_run_id = uuid.uuid4()
    conn = await asyncpg.connect(dsn=audit_agents_dsn)
    try:
        row = await conn.fetchrow(
            "INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            audit_run_id,
            "33333333-3",
            2025,
            5,
        )
        job_id = row["id"]  # type: ignore[index]

        job = ProviderJob(
            job_id=job_id,
            supplier_rut="33333333-3",
            fiscal_year=2025,
            audit_run_id=audit_run_id,
            priority=5,
        )

        result = await run_provider_pipeline(
            toolbox=None,
            job=job,
            cap_usd=Decimal("1.50"),
            db=conn,
            run_agent=_run,
        )

        # Pipeline halted after the over-cap stage — only 1 pipeline_state row.
        stage_rows = await conn.fetch(
            "SELECT stage_name FROM pipeline_state WHERE job_id = $1",
            job_id,
        )
        assert len(stage_rows) == 1
        assert stage_rows[0]["stage_name"] == "orders"

        # Partial audit_results row with UNDETERMINED + populated note.
        audit_row = await conn.fetchrow(
            "SELECT aggregate_severity, note FROM audit_results "
            "WHERE supplier_rut = $1 AND fiscal_year = $2 AND audit_run_id = $3",
            "33333333-3",
            2025,
            audit_run_id,
        )
        assert audit_row is not None
        assert audit_row["aggregate_severity"] == "UNDETERMINED"
        assert audit_row["note"] is not None
        assert "cost cap" in audit_row["note"].lower()

        # provider_jobs.status flipped to 'cost_exceeded'.
        job_row = await conn.fetchrow(
            "SELECT status FROM provider_jobs WHERE id = $1",
            job_id,
        )
        assert job_row["status"] == "cost_exceeded"

        # PipelineResult wrapper reflects the halt.
        assert result.audit_result.aggregate_severity == Severity.UNDETERMINED
        assert result.halted_at_stage == "orders"
    finally:
        await conn.close()


def test_summarizer_does_not_reference_cap_usd_or_dollars() -> None:
    """Cost cap lives in the driver, NOT in any stage agent.

    AST scan over the summarizer-related module(s) confirms neither
    `cap_usd` nor `dollars` appears.
    """
    from pathlib import Path

    # The summarizer agent factory lives in agents.py. Its prompt is loaded
    # from prompts/summarizer.v1.txt. The pipeline runner is the ONLY place
    # that may see `cap_usd` or accumulate `dollars`. We scan the relevant
    # non-runner source files.
    root = Path(__file__).resolve().parents[2] / "src" / "audit_agents"
    targets = [
        root / "agents.py",
        root / "prompts" / "personas.py",
    ]
    for target in targets:
        if not target.exists():
            continue
        src = target.read_text(encoding="utf-8")
        tree = ast.parse(src)
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif (isinstance(node, ast.keyword) and node.arg) or isinstance(node, ast.arg):
                names.add(node.arg)
        assert "cap_usd" not in names, f"{target} must not reference cap_usd"
        assert "dollars" not in names, f"{target} must not reference dollars"

        # Also scan string literals — defensive, in case a prompt mentions it.
        # Only fail if the literal matches cap_usd as a whole token.
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert "cap_usd" not in node.value, f"{target} has cap_usd in a string literal"
