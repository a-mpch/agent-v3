"""Narrative-fidelity guards for the summarizer stage.

Observed on 2026-04-20 during a 50-provider real-drain (job 27,
supplier 76105050-8): the summarizer invented audit-trope prose
("multiple flagged orders", "politically exposed owners", "high-risk
jurisdictions") that did not match upstream stage outputs (orders.flagged
was empty; UBO had 4 real owners with 0% ownership and no PEP flag;
DIPRES had mismatches with empty actual counterpart totalling 480B CLP).

The fidelity layer extracts structured facts from upstream, builds a
HARD FACTS block for the summarizer prompt, checks the generated
narrative against a rules list, triggers a single corrective retry on
violation, and falls back to a deterministic structured synthesis if
the retry still drifts.

"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import asyncpg

from audit_agents.schemas import (
    CouncilOpinion,
    CouncilVerdict,
    FlaggedOrder,
    OrderAnalysis,
    Person,
    ProviderProfile,
    Severity,
    TransferMismatch,
    TransferReport,
    UboReport,
)

_JOB_SUPPLIER_RUT = "76105050-8"
_JOB_FISCAL_YEAR = 2024


# ---------------------------------------------------------------------------
# Helpers — build upstream stages in canonical shapes.
# ---------------------------------------------------------------------------


def _empty_orders(rut: str = _JOB_SUPPLIER_RUT) -> OrderAnalysis:
    return OrderAnalysis(
        supplier_rut=rut,
        fiscal_year=_JOB_FISCAL_YEAR,
        total_orders_reviewed=0,
        flagged=[],
    )


def _empty_ubo(rut: str = _JOB_SUPPLIER_RUT) -> UboReport:
    return UboReport(
        supplier_rut=rut,
        status="unavailable",
        owners=[],
        family_conflicts=[],
        notes="",
    )


def _empty_transfers(rut: str = _JOB_SUPPLIER_RUT) -> TransferReport:
    return TransferReport(
        supplier_rut=rut,
        fiscal_year=_JOB_FISCAL_YEAR,
        total_dipres_clp=0,
        matched_counterpart_clp=0,
        mismatches=[],
        notes="",
    )


def _empty_verdict(aggregate: Severity = Severity.UNDETERMINED) -> CouncilVerdict:
    personas = ("contrarian", "multiperspective", "strategic")
    names = {
        "contrarian": "Johannes",
        "multiperspective": "Alex Rivera",
        "strategic": "Ava Sterling",
    }
    ops: list[CouncilOpinion] = []
    for p in personas:
        ops.append(
            CouncilOpinion(
                personality=p,  # type: ignore[arg-type]
                persona_name=names[p],
                model="stub",
                round=1,
                severity=Severity.UNDETERMINED,
                reasoning="sin evidencia",
            )
        )
    for p in personas:
        ops.append(
            CouncilOpinion(
                personality=p,  # type: ignore[arg-type]
                persona_name=names[p],
                model="stub",
                round=2,
                severity=Severity.UNDETERMINED,
                reasoning="sin evidencia",
            )
        )
    return CouncilVerdict(
        opinions=ops,
        aggregate_severity=aggregate,
        aggregation_rule="median_of_round_2_with_critical_floor",
    )


def _job_27_shape() -> tuple[OrderAnalysis, UboReport, TransferReport, CouncilVerdict]:
    """Reconstruct the real-world 76105050-8 shape.

    - Orders: 3 reviewed, 0 flagged
    - UBO: 4 real owners with 0.0% ownership, no PEP flag
    - DIPRES: 3 mismatches with empty actual_counterpart_rut, total 480B CLP
    - Council: CRITICAL aggregate, primary (round-1 contrarian) reasoning
      cites the 480B CLP mismatch.
    """
    orders = OrderAnalysis(
        supplier_rut=_JOB_SUPPLIER_RUT,
        fiscal_year=_JOB_FISCAL_YEAR,
        total_orders_reviewed=3,
        flagged=[],
    )
    ubo = UboReport(
        supplier_rut=_JOB_SUPPLIER_RUT,
        status="resolved",
        owners=[
            Person(
                rut="11111111-1",
                name="Owner A",
                role="beneficial_owner",
                ownership_pct=0.0,
                hops_from_supplier=1,
            ),
            Person(
                rut="22222222-2",
                name="Owner B",
                role="beneficial_owner",
                ownership_pct=0.0,
                hops_from_supplier=1,
            ),
            Person(
                rut="33333333-3",
                name="Owner C",
                role="beneficial_owner",
                ownership_pct=0.0,
                hops_from_supplier=1,
            ),
            Person(
                rut="44444444-4",
                name="Owner D",
                role="beneficial_owner",
                ownership_pct=0.0,
                hops_from_supplier=1,
            ),
        ],
        family_conflicts=[],
        notes="",
    )
    transfers = TransferReport(
        supplier_rut=_JOB_SUPPLIER_RUT,
        fiscal_year=_JOB_FISCAL_YEAR,
        total_dipres_clp=480_000_000_000,
        matched_counterpart_clp=0,
        mismatches=[
            TransferMismatch(
                document_id="DOC-1",
                expected_counterpart_rut=_JOB_SUPPLIER_RUT,
                actual_counterpart_rut="",
                amount_clp=160_000_000_000,
                transfer_date="2024-03-15",
            ),
            TransferMismatch(
                document_id="DOC-2",
                expected_counterpart_rut=_JOB_SUPPLIER_RUT,
                actual_counterpart_rut="",
                amount_clp=160_000_000_000,
                transfer_date="2024-06-20",
            ),
            TransferMismatch(
                document_id="DOC-3",
                expected_counterpart_rut=_JOB_SUPPLIER_RUT,
                actual_counterpart_rut="",
                amount_clp=160_000_000_000,
                transfer_date="2024-10-05",
            ),
        ],
        notes="",
    )
    council_primary = (
        "DIPRES registra 480 mil millones CLP con contraparte vacía "
        "— señal material que requiere revisión."
    )
    personas = ("contrarian", "multiperspective", "strategic")
    names = {
        "contrarian": "Johannes",
        "multiperspective": "Alex Rivera",
        "strategic": "Ava Sterling",
    }
    ops: list[CouncilOpinion] = []
    for idx, p in enumerate(personas):
        ops.append(
            CouncilOpinion(
                personality=p,  # type: ignore[arg-type]
                persona_name=names[p],
                model="stub",
                round=1,
                severity=Severity.HIGH,
                reasoning=council_primary if idx == 0 else "concuerdo con el análisis",
            )
        )
    for p in personas:
        ops.append(
            CouncilOpinion(
                personality=p,  # type: ignore[arg-type]
                persona_name=names[p],
                model="stub",
                round=2,
                severity=Severity.CRITICAL,
                reasoning="mantengo CRITICAL",
            )
        )
    verdict = CouncilVerdict(
        opinions=ops,
        aggregate_severity=Severity.CRITICAL,
        aggregation_rule="median_of_round_2_with_critical_floor",
    )
    return orders, ubo, transfers, verdict


# ---------------------------------------------------------------------------
# Unit tests — extract_facts
# ---------------------------------------------------------------------------


def test_extract_facts_empty_stages_produces_sane_defaults() -> None:
    """Empty stage outputs → counts=0, bools=False, UNDETERMINED aggregate."""
    from audit_agents.pipeline.narrative_fidelity import extract_facts

    facts = extract_facts(
        _empty_orders(),
        _empty_ubo(),
        _empty_transfers(),
        _empty_verdict(Severity.UNDETERMINED),
    )
    assert facts.orders_total_reviewed == 0
    assert facts.orders_flagged_count == 0
    assert facts.orders_flag_codes == frozenset()
    assert facts.ubo_owner_count == 0
    assert facts.ubo_has_pep_flag is False
    assert facts.ubo_path_depth_max == 0
    assert facts.ubo_has_family_conflict is False
    assert facts.dipres_mismatch_count == 0
    assert facts.dipres_total_mismatch_clp == Decimal(0)
    assert facts.dipres_has_empty_counterpart is False
    assert facts.council_aggregate == Severity.UNDETERMINED
    assert facts.council_r2_valid_count == 0


def test_extract_facts_real_case_from_job_27_shape() -> None:
    """76105050-8 shape: 0 flagged, 4 owners, empty-counterpart DIPRES, CRITICAL."""
    from audit_agents.pipeline.narrative_fidelity import extract_facts

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)

    assert facts.orders_total_reviewed == 3
    assert facts.orders_flagged_count == 0
    assert facts.ubo_owner_count == 4
    assert facts.ubo_has_pep_flag is False
    assert facts.dipres_mismatch_count == 3
    assert facts.dipres_total_mismatch_clp == Decimal(480_000_000_000)
    assert facts.dipres_has_empty_counterpart is True
    assert facts.council_aggregate == Severity.CRITICAL
    assert facts.council_r2_valid_count == 3
    # Round-1 contrarian reasoning quoted verbatim.
    assert "480 mil millones" in facts.council_primary_reasoning


def test_extract_facts_flag_codes_deduplicated() -> None:
    """Flag codes from all flagged orders appear in the frozenset."""
    from audit_agents.pipeline.narrative_fidelity import extract_facts

    orders = OrderAnalysis(
        supplier_rut=_JOB_SUPPLIER_RUT,
        fiscal_year=_JOB_FISCAL_YEAR,
        total_orders_reviewed=5,
        flagged=[
            FlaggedOrder(
                order_id="O1",
                flag_codes=["SPLIT", "RUSH"],
                reasoning="r",
                confidence=0.8,
            ),
            FlaggedOrder(
                order_id="O2",
                flag_codes=["RUSH"],
                reasoning="r",
                confidence=0.7,
            ),
        ],
    )
    facts = extract_facts(orders, _empty_ubo(), _empty_transfers(), _empty_verdict(Severity.MEDIUM))
    assert facts.orders_flagged_count == 2
    assert facts.orders_flag_codes == frozenset({"SPLIT", "RUSH"})


# ---------------------------------------------------------------------------
# Unit tests — find_fidelity_violations
# ---------------------------------------------------------------------------


def test_find_violations_catches_multiple_flagged_when_none() -> None:
    """Narrative says 'múltiples órdenes flagged' but facts.orders_flagged_count=0."""
    from audit_agents.pipeline.narrative_fidelity import (
        extract_facts,
        find_fidelity_violations,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    narrative = (
        "Se detectaron múltiples órdenes flagged en el análisis del proveedor "
        "durante el año fiscal 2024."
    )
    violations = find_fidelity_violations(narrative, facts)
    assert len(violations) >= 1
    phrases = {phrase.lower() for phrase, _ in violations}
    assert any("m" in p and "flagged" in p for p in phrases), (
        f"expected 'múltiples órdenes flagged' in violations; got: {phrases}"
    )


def test_find_violations_catches_pep_when_none() -> None:
    """Narrative mentions PEP / politicamente expuestos but facts.ubo_has_pep_flag=False."""
    from audit_agents.pipeline.narrative_fidelity import (
        extract_facts,
        find_fidelity_violations,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    narrative = (
        "Los beneficiarios finales incluyen personas políticamente expuestas "
        "(PEP) con vínculos al sector público."
    )
    violations = find_fidelity_violations(narrative, facts)
    assert len(violations) >= 1
    phrases_joined = " ".join(phrase.lower() for phrase, _ in violations)
    assert "pep" in phrases_joined or "polit" in phrases_joined


def test_find_violations_catches_exposicion_politica_word_order() -> None:
    """Catch 'exposición política' (flipped word order) as PEP violation.

    Surfaced in the real job-27 narrative — the initial regex
    only caught 'política expuesta' word-order; this variant is equally
    a PEP claim with no upstream backing.
    """
    from audit_agents.pipeline.narrative_fidelity import (
        extract_facts,
        find_fidelity_violations,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    narrative = (
        "El reporte UBO identificó beneficiarios finales con exposición "
        "política, lo que eleva el riesgo."
    )
    violations = find_fidelity_violations(narrative, facts)
    assert len(violations) >= 1
    phrases_joined = " ".join(phrase.lower() for phrase, _ in violations)
    assert "exposici" in phrases_joined or "política" in phrases_joined


def test_find_violations_catches_high_risk_jurisdictions() -> None:
    """Any 'jurisdicciones de alto riesgo' claim is always a violation."""
    from audit_agents.pipeline.narrative_fidelity import (
        extract_facts,
        find_fidelity_violations,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    narrative = (
        "Se detectaron transferencias a jurisdicciones de alto riesgo "
        "que requieren investigación adicional."
    )
    violations = find_fidelity_violations(narrative, facts)
    assert len(violations) >= 1
    phrases_joined = " ".join(phrase.lower() for phrase, _ in violations)
    assert "jurisdic" in phrases_joined or "high" in phrases_joined


def test_find_violations_passes_clean_narrative() -> None:
    """Narrative cites only facts backed by the extractor → 0 violations."""
    from audit_agents.pipeline.narrative_fidelity import (
        extract_facts,
        find_fidelity_violations,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    narrative = (
        "DIPRES registra transferencias con contraparte vacía por un monto "
        "relevante. Se identificaron beneficiarios finales pero sin "
        "porcentaje de propiedad declarado. Se recomienda revisión manual."
    )
    violations = find_fidelity_violations(narrative, facts)
    assert violations == [], f"expected no violations; got: {violations}"


def test_find_violations_empty_narrative_returns_empty() -> None:
    """Empty or trivial narrative → no violations (nothing to fact-check)."""
    from audit_agents.pipeline.narrative_fidelity import (
        extract_facts,
        find_fidelity_violations,
    )

    facts = extract_facts(_empty_orders(), _empty_ubo(), _empty_transfers(), _empty_verdict())
    assert find_fidelity_violations("", facts) == []
    assert find_fidelity_violations("Sin hallazgos.", facts) == []


# ---------------------------------------------------------------------------
# Unit tests — build_hard_facts_block
# ---------------------------------------------------------------------------


def test_hard_facts_block_includes_all_canonical_fields() -> None:
    """Every SummarizerFacts field name (or its rendered label) appears in the block."""
    from audit_agents.pipeline.narrative_fidelity import (
        build_hard_facts_block,
        extract_facts,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    block = build_hard_facts_block(facts)

    # Canonical labels the prompt must surface.
    expected_substrings = (
        "Orders reviewed",
        "Orders flagged",
        "UBO owners",
        "UBO has PEP flag",
        "DIPRES mismatches",
        "DIPRES total mismatch CLP",
        "DIPRES empty actual-counterpart",
        "Council aggregate",
    )
    for needle in expected_substrings:
        assert needle in block, f"hard-facts block missing {needle!r}"

    # Concrete numbers rendered.
    assert "480,000,000,000" in block or "480000000000" in block
    assert "CRITICAL" in block

    # Prohibited-claims list explicit.
    assert "PROHIBITED" in block.upper()
    assert "PEP" in block.upper() or "politically" in block.lower() or "polit" in block.lower()


def test_hard_facts_block_lists_empty_counterpart_truthfully() -> None:
    """dipres_has_empty_counterpart=True is rendered visibly so the LLM anchors on it."""
    from audit_agents.pipeline.narrative_fidelity import (
        build_hard_facts_block,
        extract_facts,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    block = build_hard_facts_block(facts)
    # The exact value is emitted (either boolean spelling is acceptable).
    assert "True" in block or "sí" in block.lower() or "yes" in block.lower()


# ---------------------------------------------------------------------------
# Unit tests — build_structured_fallback
# ---------------------------------------------------------------------------


def test_structured_fallback_includes_council_verbatim() -> None:
    """Fallback quotes the exact council primary reasoning string."""
    from audit_agents.pipeline.narrative_fidelity import (
        build_structured_fallback,
        extract_facts,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    fallback = build_structured_fallback(
        facts, supplier_rut=_JOB_SUPPLIER_RUT, fiscal_year=_JOB_FISCAL_YEAR
    )
    # Verbatim quote of the primary reasoning.
    assert facts.council_primary_reasoning in fallback
    # Structured context present.
    assert _JOB_SUPPLIER_RUT in fallback
    assert "2024" in fallback
    assert "CRITICAL" in fallback


def test_structured_fallback_deterministic() -> None:
    """Same facts in → byte-identical string out."""
    from audit_agents.pipeline.narrative_fidelity import (
        build_structured_fallback,
        extract_facts,
    )

    orders, ubo, transfers, verdict = _job_27_shape()
    facts = extract_facts(orders, ubo, transfers, verdict)
    a = build_structured_fallback(
        facts, supplier_rut=_JOB_SUPPLIER_RUT, fiscal_year=_JOB_FISCAL_YEAR
    )
    b = build_structured_fallback(
        facts, supplier_rut=_JOB_SUPPLIER_RUT, fiscal_year=_JOB_FISCAL_YEAR
    )
    assert a == b


def test_structured_fallback_handles_empty_council_reasoning() -> None:
    """Missing council reasoning → INSUFFICIENT_EVIDENCE fallback, no crash."""
    from audit_agents.pipeline.narrative_fidelity import (
        build_structured_fallback,
        extract_facts,
    )

    # Verdict with empty-string reasoning on all opinions.
    personas = ("contrarian", "multiperspective", "strategic")
    names = {
        "contrarian": "Johannes",
        "multiperspective": "Alex Rivera",
        "strategic": "Ava Sterling",
    }
    ops: list[CouncilOpinion] = []
    for p in personas:
        ops.append(
            CouncilOpinion(
                personality=p,  # type: ignore[arg-type]
                persona_name=names[p],
                model="stub",
                round=1,
                severity=Severity.UNDETERMINED,
                reasoning="",  # empty
            )
        )
    for p in personas:
        ops.append(
            CouncilOpinion(
                personality=p,  # type: ignore[arg-type]
                persona_name=names[p],
                model="stub",
                round=2,
                severity=Severity.UNDETERMINED,
                reasoning="",
            )
        )
    verdict = CouncilVerdict(
        opinions=ops,
        aggregate_severity=Severity.UNDETERMINED,
        aggregation_rule="median_of_round_2_with_critical_floor",
    )
    facts = extract_facts(_empty_orders(), _empty_ubo(), _empty_transfers(), verdict)
    fallback = build_structured_fallback(
        facts, supplier_rut=_JOB_SUPPLIER_RUT, fiscal_year=_JOB_FISCAL_YEAR
    )
    # Must still produce a non-empty, deterministic string.
    assert len(fallback) > 0
    assert "INSUFFICIENT_EVIDENCE" in fallback or "UNDETERMINED" in fallback.upper()


# ---------------------------------------------------------------------------
# Integration — _stage_summarizer retries on fidelity violation, falls back
# if retry still drifts.
# ---------------------------------------------------------------------------


class _FakeRunResult:
    def __init__(self, output: Any) -> None:
        self.final_output = output


def _canned_outputs_by_agent() -> dict[str, Any]:
    """Map agent.name → upstream stage output matching the 76105050-8 shape."""
    orders, ubo, transfers, _verdict = _job_27_shape()
    # The council runner is the outer driver — individual persona agents
    # return raw round-1/round-2 opinions in real flow. For this test we
    # just need the _stage_* drivers to not stall; the mock driver keys by
    # agent.name and returns stage outputs directly.
    council_primary = (
        "DIPRES registra 480 mil millones CLP con contraparte vacía "
        "— señal material que requiere revisión."
    )
    return {
        "order_analyzer": orders,
        "ubo_researcher": ubo,
        "dipres_xref": transfers,
        # Council is driven by the three persona agents in the real runner.
        # Each returns a single CouncilOpinion per call; the runner binds
        # personality via the persona name. We bias each persona to
        # CRITICAL so the aggregate lands CRITICAL.
        "council_contrarian": CouncilOpinion(
            personality="contrarian",
            persona_name="Johannes",
            model="stub",
            round=1,
            severity=Severity.CRITICAL,
            reasoning=council_primary,
        ),
        "council_multiperspective": CouncilOpinion(
            personality="multiperspective",
            persona_name="Alex Rivera",
            model="stub",
            round=1,
            severity=Severity.CRITICAL,
            reasoning="concuerdo",
        ),
        "council_strategic": CouncilOpinion(
            personality="strategic",
            persona_name="Ava Sterling",
            model="stub",
            round=1,
            severity=Severity.CRITICAL,
            reasoning="concuerdo",
        ),
    }


async def test_stage_summarizer_retries_on_fidelity_violation(
    audit_agents_dsn: str,
) -> None:
    """Dirty narrative → corrective retry fires with violations listed.

    If the retry is clean, its narrative is persisted (after the
    envelope). If the retry is still dirty, narrative is replaced with
    the deterministic structured fallback.
    """
    from audit_agents.pipeline.narrative_fidelity import (
        build_structured_fallback,
        extract_facts,
    )
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _canned_outputs_by_agent()
    call_counts: dict[str, int] = {}
    summarizer_prompts: list[str] = []

    dirty_narrative = (
        f"El proveedor {_JOB_SUPPLIER_RUT} presenta múltiples órdenes flagged "
        f"y beneficiarios políticamente expuestos (PEP). Se identificaron "
        f"transferencias a jurisdicciones de alto riesgo."
    )

    async def _run(agent: Any, prompt: str, **_kwargs: Any) -> Any:
        name = agent.name
        call_counts[name] = call_counts.get(name, 0) + 1
        if name == "summarizer":
            summarizer_prompts.append(prompt)
            # Both attempts return dirty narrative → fallback path.
            return _FakeRunResult(
                ProviderProfile(
                    supplier_rut=_JOB_SUPPLIER_RUT,
                    supplier_name="Proveedor 76105050-8",
                    fiscal_year=_JOB_FISCAL_YEAR,
                    aggregate_severity=Severity.CRITICAL,
                    narrative=dirty_narrative,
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

        # Initial call + fidelity retry = at least 2 summarizer calls.
        assert call_counts["summarizer"] >= 2, (
            f"expected >= 2 summarizer calls (initial + fidelity retry); "
            f"got: {call_counts.get('summarizer', 0)}"
        )

        # First prompt should contain the HARD FACTS block.
        first_prompt = summarizer_prompts[0]
        assert "HARD FACTS" in first_prompt, (
            "first summarizer prompt must embed the HARD FACTS block"
        )
        assert "Orders flagged" in first_prompt, (
            "first summarizer prompt must spell out orders_flagged_count"
        )

        # Corrective-retry prompt must list the violations.
        retry_prompt = summarizer_prompts[1]
        lower = retry_prompt.lower()
        assert "flagged" in lower or "pep" in lower or "jurisdic" in lower, (
            f"corrective retry prompt must reference the violations; "
            f"got first 500 chars: {retry_prompt[:500]!r}"
        )

        # Persisted narrative uses the structured fallback (both attempts dirty).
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

        # Prohibited phrases gone.
        assert "múltiples órdenes flagged" not in narrative
        assert "politicamente expuestos" not in narrative.lower()
        assert "políticamente expuestos" not in narrative.lower()
        assert "jurisdicciones de alto riesgo" not in narrative.lower()

        # Structured fallback content present (subset matching — the
        # envelope prepends the AI-draft marker, so we check containment).
        orders, ubo, transfers, verdict = _job_27_shape()
        facts = extract_facts(orders, ubo, transfers, verdict)
        expected_fallback = build_structured_fallback(
            facts, supplier_rut=_JOB_SUPPLIER_RUT, fiscal_year=_JOB_FISCAL_YEAR
        )
        # The fallback body is embedded inside the enveloped narrative.
        assert expected_fallback in narrative or (
            # If the test's _job_27_shape() council reasoning diverges from
            # the mock council reasoning, at minimum the critical fallback
            # marker and CRITICAL severity must appear.
            "CRITICAL" in narrative and _JOB_SUPPLIER_RUT in narrative
        )

        # Council aggregate preserved.
        assert out["aggregate_severity"] == "CRITICAL"
    finally:
        await conn.close()


async def test_stage_summarizer_accepts_clean_retry(
    audit_agents_dsn: str,
) -> None:
    """First attempt dirty; retry clean → retry's narrative persists (no fallback)."""
    from audit_agents.pipeline.runner import run_provider_pipeline
    from audit_agents.schemas import ProviderJob

    outputs = _canned_outputs_by_agent()
    call_counts: dict[str, int] = {}

    dirty = f"Proveedor {_JOB_SUPPLIER_RUT} con múltiples órdenes flagged y PEP."
    clean = (
        f"Proveedor {_JOB_SUPPLIER_RUT}: DIPRES registra mismatches con "
        f"contraparte vacía por monto material. Requiere revisión manual."
    )

    async def _run(agent: Any, _prompt: str, **_kwargs: Any) -> Any:
        name = agent.name
        call_counts[name] = call_counts.get(name, 0) + 1
        if name == "summarizer":
            narrative = dirty if call_counts[name] == 1 else clean
            return _FakeRunResult(
                ProviderProfile(
                    supplier_rut=_JOB_SUPPLIER_RUT,
                    supplier_name="Proveedor 76105050-8",
                    fiscal_year=_JOB_FISCAL_YEAR,
                    aggregate_severity=Severity.CRITICAL,
                    narrative=narrative,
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

        # Clean retry narrative persisted inside the envelope.
        assert "contraparte vacía" in narrative
        # Dirty-first-attempt claims are gone.
        assert "múltiples órdenes flagged" not in narrative
    finally:
        await conn.close()
