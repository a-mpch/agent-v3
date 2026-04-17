"""JSON-mode failure path in council.

When a persona returns malformed JSON (simulated here by a mock Runner
that raises a schema-parse error twice), the orchestrator emits a single
structured retry. If the retry also fails, that persona's opinion
becomes `Severity.UNDETERMINED` for that round with a
`failure_mode='json_parse_error'` marker in the dissent_summary.

UNDETERMINED opinions drop out of the median calculation — the remaining
two valid round-2 opinions determine the aggregate.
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


def _base_canned() -> dict[str, Any]:
    return {
        "order_analyzer": OrderAnalysis(
            supplier_rut="44444444-4",
            fiscal_year=2025,
            total_orders_reviewed=1,
            flagged=[],
        ),
        "ubo_researcher": UboReport(
            supplier_rut="44444444-4",
            status="resolved",
            owners=[],
            family_conflicts=[],
            notes="",
        ),
        "dipres_xref": TransferReport(
            supplier_rut="44444444-4",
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
            severity=Severity.MEDIUM,
            reasoning="r",
        ),
        "council_multiperspective": CouncilOpinion(
            personality="multiperspective",
            persona_name="Alex Rivera",
            model="litellm/xai/grok-4.20-reasoning",
            round=1,
            severity=Severity.HIGH,
            reasoning="r",
        ),
        "council_strategic": CouncilOpinion(
            personality="strategic",
            persona_name="Ava Sterling",
            model="litellm/xai/grok-4.20-reasoning",
            round=1,
            severity=Severity.HIGH,
            reasoning="r",
        ),
        "summarizer": ProviderProfile(
            supplier_rut="44444444-4",
            supplier_name="Y",
            fiscal_year=2025,
            aggregate_severity=Severity.MEDIUM,
            narrative="",
            evidence_refs=[],
            recommended_actions=[],
        ),
    }


class _JsonParseError(Exception):
    """Simulates a `pydantic.ValidationError` emitted when Runner cannot
    coerce the model's raw text into a `CouncilOpinion`."""


async def test_persona_failing_twice_becomes_undetermined(
    audit_agents_dsn: str,
) -> None:
    """Contrarian persona fails JSON parse twice → UNDETERMINED opinion;
    the other two personas still emit valid opinions → aggregate proceeds."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _base_canned()

    call_counts: dict[str, int] = {}

    class _FakeRunResult:
        def __init__(self, out: Any) -> None:
            self.final_output = out

    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        name = agent.name
        call_counts[name] = call_counts.get(name, 0) + 1
        # Contrarian: fail twice on every invocation — that is, BOTH the
        # initial call AND the structured retry, for BOTH rounds. This
        # simulates Grok persistently returning malformed JSON for that
        # persona.
        if name == "council_contrarian":
            raise _JsonParseError("schema validation failed (simulated)")
        return _FakeRunResult(outputs[name])

    audit_run_id = uuid.uuid4()
    conn = await asyncpg.connect(dsn=audit_agents_dsn)
    try:
        row = await conn.fetchrow(
            "INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            audit_run_id,
            "44444444-4",
            2025,
            5,
        )
        job_id = row["id"]  # type: ignore[index]

        job = ProviderJob(
            job_id=job_id,
            supplier_rut="44444444-4",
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
            parse_error_types=(_JsonParseError,),
        )

        # Aggregate proceeded over the two valid personas (HIGH, HIGH) →
        # median_low([3,3]) = 3 → HIGH.
        assert result.audit_result.aggregate_severity == Severity.HIGH

        # Council opinions JSONB has one UNDETERMINED opinion per round
        # for the contrarian.
        council_row = await conn.fetchrow(
            "SELECT output_json FROM pipeline_state WHERE job_id = $1 AND stage_name = 'council'",
            job_id,
        )
        import json as _json

        council_output = council_row["output_json"]  # type: ignore[index]
        if isinstance(council_output, str):
            council_output = _json.loads(council_output)
        opinions = council_output["opinions"]
        assert len(opinions) == 6
        undetermined_contrarian = [
            o
            for o in opinions
            if o["personality"] == "contrarian" and o["severity"] == "UNDETERMINED"
        ]
        assert len(undetermined_contrarian) == 2, (
            "Contrarian failed both rounds → UNDETERMINED twice"
        )
        for op in undetermined_contrarian:
            assert op.get("dissent_summary") is not None
            assert (
                "json_parse_error" in (op["dissent_summary"] or "").lower()
                or "schema validation" in (op["dissent_summary"] or "").lower()
            )

        # Prove retry happened: contrarian was called 2x per round (initial
        # + retry) x 2 rounds = 4 times total.
        assert call_counts.get("council_contrarian", 0) == 4, (
            f"Expected 4 contrarian invocations (2 rounds x 2 attempts), "
            f"got {call_counts.get('council_contrarian', 0)}"
        )
    finally:
        await conn.close()


async def test_all_three_personas_failing_yields_undetermined_aggregate(
    audit_agents_dsn: str,
) -> None:
    """All three round-2 opinions UNDETERMINED → aggregate UNDETERMINED."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _base_canned()

    class _FakeRunResult:
        def __init__(self, out: Any) -> None:
            self.final_output = out

    async def _run(agent: Any, _input: Any, **_kwargs: Any) -> Any:
        if agent.name.startswith("council_"):
            raise _JsonParseError("schema validation failed")
        return _FakeRunResult(outputs[agent.name])

    audit_run_id = uuid.uuid4()
    conn = await asyncpg.connect(dsn=audit_agents_dsn)
    try:
        row = await conn.fetchrow(
            "INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            audit_run_id,
            "55555555-5",
            2025,
            5,
        )
        job_id = row["id"]  # type: ignore[index]

        job = ProviderJob(
            job_id=job_id,
            supplier_rut="55555555-5",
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
            parse_error_types=(_JsonParseError,),
        )
        # Summarizer still runs (we return a real ProviderProfile canned output),
        # but the council verdict was UNDETERMINED, which the runner persists on
        # the audit_results row.
        assert result.audit_result.aggregate_severity == Severity.UNDETERMINED
    finally:
        await conn.close()


@pytest.fixture
def _unused() -> None:
    """Silence pyflakes in case we expand this file."""
    return None
