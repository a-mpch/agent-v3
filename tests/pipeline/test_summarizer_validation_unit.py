"""Unit tests for the summarizer anti-hallucination helpers (Fix 4).

Exercises the three pure functions that live in
`audit_agents.pipeline.summarizer_validation`:

- `extract_ruts_from_text(narrative)` -> set[str]
- `build_rut_whitelist(...)` -> set[str]
- `find_extraneous_ruts(narrative, whitelist)` -> set[str]

Canonical whitelist format: no dots, uppercase DV (same shape
`guards.normalize_rut` emits so set operations compose cleanly).
"""

from __future__ import annotations

from audit_agents.schemas import (
    CouncilOpinion,
    CouncilVerdict,
    FamilyConflict,
    FlaggedOrder,
    OrderAnalysis,
    Person,
    Severity,
    TransferMismatch,
    TransferReport,
    UboReport,
)

# ---------------------------------------------------------------------------
# extract_ruts_from_text
# ---------------------------------------------------------------------------


def test_extract_finds_dotted_rut() -> None:
    from audit_agents.pipeline.summarizer_validation import extract_ruts_from_text

    found = extract_ruts_from_text("El proveedor 76.543.210-9 cobró fondos.")
    assert found == {"76543210-9"}


def test_extract_finds_plain_rut() -> None:
    from audit_agents.pipeline.summarizer_validation import extract_ruts_from_text

    found = extract_ruts_from_text("RUT 10000001-6 flagged.")
    assert found == {"10000001-6"}


def test_extract_canonicalises_k_to_upper() -> None:
    from audit_agents.pipeline.summarizer_validation import extract_ruts_from_text

    found = extract_ruts_from_text("RUT 1000005-k and 1000005-K")
    # Both collapse to the same canonical form.
    assert found == {"1000005-K"}


def test_extract_multiple_ruts() -> None:
    from audit_agents.pipeline.summarizer_validation import extract_ruts_from_text

    text = "El proveedor 10000001-6 transfirió a 15000002-5 y a 76.543.210-9."
    found = extract_ruts_from_text(text)
    assert found == {"10000001-6", "15000002-5", "76543210-9"}


def test_extract_ignores_non_rut_numeric_noise() -> None:
    from audit_agents.pipeline.summarizer_validation import extract_ruts_from_text

    # Plain numbers, phone numbers, years — not RUT-shaped.
    text = "En 2025 la OC 123456 costó 1000000 pesos; tel 22-5551234."
    found = extract_ruts_from_text(text)
    assert found == set()


def test_extract_empty_string() -> None:
    from audit_agents.pipeline.summarizer_validation import extract_ruts_from_text

    assert extract_ruts_from_text("") == set()


# ---------------------------------------------------------------------------
# build_rut_whitelist
# ---------------------------------------------------------------------------


def _orders(supplier: str) -> OrderAnalysis:
    return OrderAnalysis(
        supplier_rut=supplier,
        fiscal_year=2025,
        total_orders_reviewed=1,
        flagged=[
            FlaggedOrder(
                order_id="OC-2025-1",
                flag_codes=["SPLIT"],
                reasoning="suspicious",
                confidence=0.7,
            )
        ],
    )


def _ubo(supplier: str, owner_rut: str) -> UboReport:
    return UboReport(
        supplier_rut=supplier,
        status="resolved",
        owners=[
            Person(
                rut=owner_rut,
                name="María",
                role="beneficial_owner",
                ownership_pct=100.0,
                hops_from_supplier=1,
            )
        ],
        family_conflicts=[],
        notes="",
    )


def _ubo_with_conflict(
    supplier: str, owner_rut: str, employee_rut: str, family_rut: str
) -> UboReport:
    return UboReport(
        supplier_rut=supplier,
        status="resolved",
        owners=[
            Person(
                rut=owner_rut,
                name="María",
                role="beneficial_owner",
                ownership_pct=100.0,
                hops_from_supplier=1,
            )
        ],
        family_conflicts=[
            FamilyConflict(
                employee_rut=employee_rut,
                employee_name="José",
                employee_org="MINSAL",
                relationship="hermano",
                family_rut=family_rut,
                path_description="hermano de la beneficiaria",
            )
        ],
        notes="",
    )


def _transfers(supplier: str, counterpart: str) -> TransferReport:
    return TransferReport(
        supplier_rut=supplier,
        fiscal_year=2025,
        total_dipres_clp=1000,
        matched_counterpart_clp=0,
        mismatches=[
            TransferMismatch(
                document_id="DIP-1",
                expected_counterpart_rut=supplier,
                actual_counterpart_rut=counterpart,
                amount_clp=1000,
                transfer_date="2025-05-01",
            )
        ],
        notes="",
    )


def _verdict(reasoning_text: str) -> CouncilVerdict:
    op = CouncilOpinion(
        personality="contrarian",
        persona_name="Johannes",
        model="stub",
        round=2,
        severity=Severity.LOW,
        reasoning=reasoning_text,
    )
    return CouncilVerdict(
        opinions=[op] * 6,
        aggregate_severity=Severity.LOW,
        aggregation_rule="median_low",
    )


def test_whitelist_includes_job_supplier_rut() -> None:
    from audit_agents.pipeline.summarizer_validation import build_rut_whitelist

    wl = build_rut_whitelist(
        job_supplier_rut="10000001-6",
        orders=_orders("10000001-6"),
        ubo=_ubo("10000001-6", "15000002-5"),
        transfers=_transfers("10000001-6", "11111111-1"),
        verdict=_verdict("no red flags"),
    )
    assert "10000001-6" in wl


def test_whitelist_includes_ubo_owner_rut() -> None:
    from audit_agents.pipeline.summarizer_validation import build_rut_whitelist

    wl = build_rut_whitelist(
        job_supplier_rut="10000001-6",
        orders=_orders("10000001-6"),
        ubo=_ubo("10000001-6", "15000002-5"),
        transfers=_transfers("10000001-6", "11111111-1"),
        verdict=_verdict("no red flags"),
    )
    assert "15000002-5" in wl


def test_whitelist_includes_dipres_counterpart_rut() -> None:
    from audit_agents.pipeline.summarizer_validation import build_rut_whitelist

    wl = build_rut_whitelist(
        job_supplier_rut="10000001-6",
        orders=_orders("10000001-6"),
        ubo=_ubo("10000001-6", "15000002-5"),
        transfers=_transfers("10000001-6", "11111111-1"),
        verdict=_verdict("no red flags"),
    )
    # Counterpart RUT from the mismatch row is a legitimate citation source.
    assert "11111111-1" in wl


def test_whitelist_includes_family_conflict_ruts() -> None:
    from audit_agents.pipeline.summarizer_validation import build_rut_whitelist

    wl = build_rut_whitelist(
        job_supplier_rut="10000001-6",
        orders=_orders("10000001-6"),
        ubo=_ubo_with_conflict(
            "10000001-6",
            owner_rut="15000002-5",
            employee_rut="16000003-1",
            family_rut="17000004-8",
        ),
        transfers=_transfers("10000001-6", "11111111-1"),
        verdict=_verdict("no red flags"),
    )
    assert {"10000001-6", "15000002-5", "16000003-1", "17000004-8"} <= wl


def test_whitelist_includes_ruts_cited_in_council_reasoning() -> None:
    from audit_agents.pipeline.summarizer_validation import build_rut_whitelist

    wl = build_rut_whitelist(
        job_supplier_rut="10000001-6",
        orders=_orders("10000001-6"),
        ubo=_ubo("10000001-6", "15000002-5"),
        transfers=_transfers("10000001-6", "11111111-1"),
        verdict=_verdict("El beneficiario 15.000.002-5 controla la sociedad."),
    )
    # Extracted from council reasoning, canonicalised (no dots).
    assert "15000002-5" in wl


def test_whitelist_rejects_invalid_ruts_silently() -> None:
    """Invalid check-digit RUTs in upstream data must not poison the whitelist.

    An upstream bug could feed a malformed RUT in; the whitelist builder
    skips those entries (try/except around normalize_rut) instead of
    raising. The ONLY guaranteed entry is the job's supplier_rut, which
    is validated at the job-queue boundary.
    """
    from audit_agents.pipeline.summarizer_validation import build_rut_whitelist

    wl = build_rut_whitelist(
        job_supplier_rut="10000001-6",
        orders=_orders("10000001-6"),
        # Owner RUT with deliberately wrong check digit — must be silently
        # dropped, not raise.
        ubo=_ubo("10000001-6", "15000002-9"),
        transfers=_transfers("10000001-6", "11111111-1"),
        verdict=_verdict(""),
    )
    # Job supplier + dipres counterpart still land; the malformed owner RUT
    # does NOT (normalize_rut raised → skipped).
    assert "10000001-6" in wl
    assert "11111111-1" in wl


# ---------------------------------------------------------------------------
# find_extraneous_ruts
# ---------------------------------------------------------------------------


def test_find_extraneous_returns_empty_when_narrative_is_clean() -> None:
    from audit_agents.pipeline.summarizer_validation import find_extraneous_ruts

    narrative = "El proveedor 10000001-6 aparece limpio; beneficiario 15000002-5."
    whitelist = {"10000001-6", "15000002-5"}
    assert find_extraneous_ruts(narrative, whitelist) == set()


def test_find_extraneous_flags_phantom_rut() -> None:
    from audit_agents.pipeline.summarizer_validation import find_extraneous_ruts

    narrative = "El proveedor 76.543.210-9 transfirió fondos a 12.345.678-9."
    whitelist = {"10000001-6", "15000002-5"}
    bad = find_extraneous_ruts(narrative, whitelist)
    # Both phantom RUTs (invalid check digits) appear in narrative but
    # aren't in the whitelist → both flagged.
    assert bad == {"76543210-9", "12345678-9"}


def test_find_extraneous_handles_dotted_vs_plain_in_narrative() -> None:
    """Narrative may use dotted or plain form; whitelist is always canonical."""
    from audit_agents.pipeline.summarizer_validation import find_extraneous_ruts

    narrative = "El RUT 10.000.001-6 y 10000001-6 son el mismo proveedor."
    whitelist = {"10000001-6"}
    assert find_extraneous_ruts(narrative, whitelist) == set()
