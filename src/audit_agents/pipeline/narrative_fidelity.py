"""Narrative-fidelity guards for the summarizer stage.

The summarizer has been observed to produce plausible-sounding audit
prose that doesn't match the upstream stage outputs (e.g., claiming
"multiple flagged orders" when orders.flagged=[], "politically exposed
owners" when UBO has no PEP flag, "high-risk jurisdictions" when we
don't track jurisdiction risk at all).

Observed on 2026-04-20 during a 50-provider real-drain (job
27, supplier 76105050-8). Sibling to the RUT whitelist and safety envelope:
GROUND THE NARRATIVE CLAIMS against upstream facts.

This module provides:

1. ``SummarizerFacts`` — a frozen dataclass of structured ground truth
   extracted from upstream stage outputs.
2. ``extract_facts(orders, ubo, transfers, verdict)`` — pure extractor.
3. ``CLAIM_RULES`` — list of (compiled-regex, predicate) pairs mapping
   Spanish audit-trope phrases to boolean predicates over the facts.
4. ``find_fidelity_violations(narrative, facts)`` — returns
   [(phrase, reason)] for every rule breach. Pure; no side effects.
5. ``build_hard_facts_block(facts)`` — renders the HARD FACTS block
   injected into the summarizer prompt so the LLM has the ground truth
   verbatim. Also spells out the PROHIBITED claim list (PEP, high-risk
   jurisdictions, money-laundering) because we don't track those upstream
   and any LLM claim there is always a hallucination.
6. ``build_structured_fallback(facts, supplier_rut, fiscal_year)`` —
   deterministic structured synthesis for the "retry still dirty" path.
   Quotes the council's primary reasoning verbatim; zero free-text
   speculation. Falls back to an INSUFFICIENT_EVIDENCE marker when the
   council reasoning is missing or empty.

All functions are pure (no I/O, no randomness). The runner composes
them between the RUT whitelist retry and the safety envelope — see
``runner._stage_summarizer``.

This is a narrative-only transform. Council aggregation, RUT policy, and the
pipeline_state UPSERT are unaffected.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from audit_agents.schemas import (
    CouncilVerdict,
    OrderAnalysis,
    Severity,
    TransferReport,
    UboReport,
)

# ---------------------------------------------------------------------------
# Structured fact record.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SummarizerFacts:
    """Structured ground-truth extracted from upstream stages.

    Every claim in the summarizer narrative must be checkable against
    one of these fields.

    Frozen so ``find_fidelity_violations`` can safely cache / reuse
    across rule iterations without accidental mutation. No methods —
    this is a pure data carrier; the behaviour lives in the module-level
    helpers.
    """

    # Orders
    orders_total_reviewed: int
    orders_flagged_count: int
    orders_flag_codes: frozenset[str]

    # UBO
    ubo_owner_count: int
    ubo_has_pep_flag: bool
    ubo_path_depth_max: int
    ubo_has_family_conflict: bool

    # DIPRES / transfers
    dipres_mismatch_count: int
    dipres_total_mismatch_clp: Decimal
    dipres_has_empty_counterpart: bool  # the 76105050-8 signature

    # Council
    council_aggregate: Severity
    council_primary_reasoning: str  # round-1 first persona, quoted verbatim
    council_r2_valid_count: int


# ---------------------------------------------------------------------------
# Extractor.
# ---------------------------------------------------------------------------


def _truthy_pep_flag(ubo: UboReport) -> bool:
    """Best-effort PEP flag detection.

    Current ``UboReport`` schema does NOT carry a first-class PEP bit;
    upstream data is silent on politically-exposed status. We therefore
    scan ``UboReport.notes`` for the token ``PEP`` (uppercase, standalone)
    as a forward-compatible hook — if the upstream connector later
    populates notes with "PEP: <name>" that surfaces here. Until then,
    the function returns False and every PEP claim is a violation.
    """
    notes = getattr(ubo, "notes", "") or ""
    # Standalone PEP token (case-sensitive, word boundary).
    return bool(re.search(r"\bPEP\b", notes))


def extract_facts(
    orders: OrderAnalysis,
    ubo: UboReport,
    transfers: TransferReport,
    verdict: CouncilVerdict,
) -> SummarizerFacts:
    """Extract structured facts for fidelity checking.

    Defensive: reads attributes via ``getattr`` where the upstream schema
    might diverge, and defaults safely. Pure; no I/O.
    """
    # Orders -----------------------------------------------------------------
    flagged = list(getattr(orders, "flagged", []) or [])
    flag_codes: set[str] = set()
    for fo in flagged:
        for code in getattr(fo, "flag_codes", []) or []:
            if isinstance(code, str) and code:
                flag_codes.add(code)

    # UBO --------------------------------------------------------------------
    owners = list(getattr(ubo, "owners", []) or [])
    ubo_has_pep = _truthy_pep_flag(ubo)
    ubo_depth_max = 0
    for owner in owners:
        hops = getattr(owner, "hops_from_supplier", 0) or 0
        if isinstance(hops, int) and hops > ubo_depth_max:
            ubo_depth_max = hops
    ubo_family = bool(list(getattr(ubo, "family_conflicts", []) or []))

    # DIPRES -----------------------------------------------------------------
    mismatches = list(getattr(transfers, "mismatches", []) or [])
    dipres_total = Decimal(0)
    dipres_empty_counterpart = False
    for m in mismatches:
        amt = getattr(m, "amount_clp", 0) or 0
        with contextlib.suppress(Exception):  # pragma: no cover - defensive
            dipres_total += Decimal(amt)
        actual = getattr(m, "actual_counterpart_rut", "") or ""
        if not actual.strip():
            dipres_empty_counterpart = True

    # Council ----------------------------------------------------------------
    opinions = list(getattr(verdict, "opinions", []) or [])
    # Primary reasoning: first round-1 opinion in canonical sort order.
    # CouncilVerdict from ``build_verdict`` sorts by (round, personality);
    # the first entry is therefore (round=1, personality="contrarian").
    # We replicate the sort here so callers passing an un-sorted verdict
    # still get the canonical primary reasoning.
    r1_sorted = sorted(
        (o for o in opinions if getattr(o, "round", None) == 1),
        key=lambda o: getattr(o, "personality", ""),
    )
    primary_reasoning = ""
    if r1_sorted:
        primary_reasoning = getattr(r1_sorted[0], "reasoning", "") or ""
    r2_valid = sum(
        1
        for o in opinions
        if getattr(o, "round", None) == 2
        and getattr(o, "severity", Severity.UNDETERMINED) != Severity.UNDETERMINED
    )

    aggregate = getattr(verdict, "aggregate_severity", Severity.UNDETERMINED)

    return SummarizerFacts(
        orders_total_reviewed=int(getattr(orders, "total_orders_reviewed", 0) or 0),
        orders_flagged_count=len(flagged),
        orders_flag_codes=frozenset(flag_codes),
        ubo_owner_count=len(owners),
        ubo_has_pep_flag=ubo_has_pep,
        ubo_path_depth_max=ubo_depth_max,
        ubo_has_family_conflict=ubo_family,
        dipres_mismatch_count=len(mismatches),
        dipres_total_mismatch_clp=dipres_total,
        dipres_has_empty_counterpart=dipres_empty_counterpart,
        council_aggregate=aggregate,
        council_primary_reasoning=primary_reasoning,
        council_r2_valid_count=r2_valid,
    )


# ---------------------------------------------------------------------------
# Claim rules.
# ---------------------------------------------------------------------------


# Each rule is a (compiled regex, predicate) pair. The regex matches an
# audit-trope phrase in the narrative; the predicate returns True IFF
# that claim is supported by the facts. A rule FAILS (== violation) when
# the regex matches AND the predicate returns False.
#
# Ordering matters only for deterministic output; we sort by first rule
# index when assembling the violations list.
CLAIM_RULES: list[tuple[re.Pattern[str], Callable[[SummarizerFacts], bool]]] = [
    # --- Orders-related -----------------------------------------------------
    # "múltiples / multiples órdenes flagged" — requires > 1
    (
        re.compile(
            r"m[uú]ltiples?\s+[óo]rdenes?\s+flagged",
            re.IGNORECASE,
        ),
        lambda f: f.orders_flagged_count > 1,
    ),
    # Generic "órdenes flagged" / "órdenes marcadas" — requires > 0
    (
        re.compile(
            r"[óo]rdenes?\s+(?:flagged|marcadas?)\b",
            re.IGNORECASE,
        ),
        lambda f: f.orders_flagged_count > 0,
    ),
    # "anomalías en órdenes" — requires > 0
    (
        re.compile(
            r"anomal[íi]as?\s+en\s+[óo]rdenes",
            re.IGNORECASE,
        ),
        lambda f: f.orders_flagged_count > 0,
    ),
    # --- UBO-related --------------------------------------------------------
    # PEP / politicamente expuestos / politically exposed persons.
    # Covers BOTH word-orders: "política/políticamente expuestos" AND
    # "exposición política" (the latter surfaced in the job-27 drain).
    (
        re.compile(
            r"pol[íi]tic\w*\s+expuest\w*"
            r"|expos\w+\s+pol[íi]tic\w*"
            r"|beneficiarios?\s+polit\w*\s+expuest\w*"
            r"|politically\s+exposed"
            r"|\bPEP\b",
            re.IGNORECASE,
        ),
        lambda f: f.ubo_has_pep_flag,
    ),
    # "estructura(s) de propiedad compleja" — requires depth >= 3.
    (
        re.compile(
            r"estructura[s]?\s+de\s+propiedad\s+complej\w*",
            re.IGNORECASE,
        ),
        lambda f: f.ubo_path_depth_max >= 3,
    ),
    # Conflict of interest / conflicto familiar.
    (
        re.compile(
            r"conflicto\s+de\s+inter[eé]s|conflicto\s+familiar",
            re.IGNORECASE,
        ),
        lambda f: f.ubo_has_family_conflict,
    ),
    # --- DIPRES-related -----------------------------------------------------
    # "jurisdicciones de alto riesgo" / "high-risk jurisdictions" — we do
    # NOT track jurisdiction risk anywhere upstream; any claim is always
    # a violation.
    (
        re.compile(
            r"jurisdicci\w*\s+de\s+alto\s+riesgo"
            r"|high[-\s]?risk\s+jurisdictions?",
            re.IGNORECASE,
        ),
        lambda f: False,
    ),
    # Money laundering / lavado de activos — we don't track this either.
    (
        re.compile(
            r"lavado\s+de\s+activos|money\s+laundering",
            re.IGNORECASE,
        ),
        lambda f: False,
    ),
    # "transferencias sospechosas" — requires at least one DIPRES mismatch.
    (
        re.compile(
            r"transferencias?\s+sospechos\w*",
            re.IGNORECASE,
        ),
        lambda f: f.dipres_mismatch_count > 0,
    ),
    # "contraparte vacía" / "empty counterpart" — requires the empty-counterpart
    # signature to be true.
    (
        re.compile(
            r"contraparte\s+vac[ií]a|empty\s+counterpart",
            re.IGNORECASE,
        ),
        lambda f: f.dipres_has_empty_counterpart,
    ),
]


def find_fidelity_violations(
    narrative: str,
    facts: SummarizerFacts,
) -> list[tuple[str, str]]:
    """Return [(matched_phrase, violation_reason)] for every rule breach.

    Pure — no side effects, no I/O. Empty narrative → empty list.
    """
    if not narrative:
        return []
    violations: list[tuple[str, str]] = []
    for pattern, predicate in CLAIM_RULES:
        if predicate(facts):
            # Claim is supported by facts; skip matching (cheaper than
            # iterating matches only to discard them).
            continue
        for match in pattern.finditer(narrative):
            phrase = match.group(0)
            reason = (
                f"no upstream evidence supports this claim given facts: "
                f"orders_flagged={facts.orders_flagged_count}, "
                f"ubo_pep={facts.ubo_has_pep_flag}, "
                f"ubo_path_depth_max={facts.ubo_path_depth_max}, "
                f"ubo_family_conflict={facts.ubo_has_family_conflict}, "
                f"dipres_mismatch={facts.dipres_mismatch_count}, "
                f"dipres_empty_counterpart={facts.dipres_has_empty_counterpart}"
            )
            violations.append((phrase, reason))
    return violations


# ---------------------------------------------------------------------------
# Prompt rendering.
# ---------------------------------------------------------------------------


def build_hard_facts_block(facts: SummarizerFacts) -> str:
    """Render the HARD FACTS block for the summarizer prompt.

    The LLM MUST ground every sentence in one of these facts; the
    prompt's constraint section lists them explicitly. The PROHIBITED
    list names claims we don't track at all (PEP, high-risk
    jurisdictions, money laundering) so the LLM is warned off those
    audit-tropes even though they feel plausible.
    """
    flag_codes_rendered: str = (
        ", ".join(sorted(facts.orders_flag_codes)) if facts.orders_flag_codes else "(none)"
    )
    # Format DIPRES total with thousands separators so the magnitude is
    # legible at a glance (480,000,000,000 not 480000000000).
    dipres_total_rendered = f"{facts.dipres_total_mismatch_clp:,}"
    aggregate_rendered = (
        facts.council_aggregate.value
        if isinstance(facts.council_aggregate, Severity)
        else str(facts.council_aggregate)
    )

    return (
        "**HARD FACTS (every narrative claim MUST be supported by these "
        "and ONLY these):**\n\n"
        f"- Orders reviewed: {facts.orders_total_reviewed}\n"
        f"- Orders flagged: {facts.orders_flagged_count}\n"
        f"- Flag codes observed: {flag_codes_rendered}\n"
        f"- UBO owners: {facts.ubo_owner_count}\n"
        f"- UBO has PEP flag: {facts.ubo_has_pep_flag}\n"
        f"- UBO max path depth: {facts.ubo_path_depth_max}\n"
        f"- UBO family conflict: {facts.ubo_has_family_conflict}\n"
        f"- DIPRES mismatches: {facts.dipres_mismatch_count}\n"
        f"- DIPRES total mismatch CLP: {dipres_total_rendered}\n"
        f"- DIPRES empty actual-counterpart: {facts.dipres_has_empty_counterpart}\n"
        f"- Council aggregate: {aggregate_rendered}\n"
        f"- Council valid round-2 opinions: {facts.council_r2_valid_count}\n\n"
        "**PROHIBITED claims (not backed by available upstream data):**\n"
        "- Politically Exposed Persons / PEP (we do not track this)\n"
        "- High-risk jurisdictions / money laundering (we do not track this)\n"
        "- Specific beneficial ownership percentages above what UBO reports\n\n"
        "Quote the council's primary reasoning verbatim when citing their "
        "verdict. Do not paraphrase into plausible-sounding prose."
    )


# ---------------------------------------------------------------------------
# Structured fallback (deterministic).
# ---------------------------------------------------------------------------


_FALLBACK_INSUFFICIENT_EVIDENCE = (
    "**INSUFFICIENT_EVIDENCE:** El consejo no produjo razonamiento "
    "primario citable. Severidad agregada: {aggregate}. Revisión manual "
    "requerida."
)


def build_structured_fallback(
    facts: SummarizerFacts,
    *,
    supplier_rut: str,
    fiscal_year: int,
) -> str:
    """Deterministic structured narrative for the "retry still dirty" path.

    Pure synthesis — quotes the council reasoning verbatim, lists the
    facts, zero free-text speculation. Byte-identical output for
    byte-identical input.

    When ``facts.council_primary_reasoning`` is empty or whitespace, falls
    back to a minimal INSUFFICIENT_EVIDENCE message so the narrative is
    never empty.
    """
    primary = (facts.council_primary_reasoning or "").strip()
    if not primary:
        aggregate = (
            facts.council_aggregate.value
            if isinstance(facts.council_aggregate, Severity)
            else str(facts.council_aggregate)
        )
        return _FALLBACK_INSUFFICIENT_EVIDENCE.format(aggregate=aggregate)

    aggregate_rendered = (
        facts.council_aggregate.value
        if isinstance(facts.council_aggregate, Severity)
        else str(facts.council_aggregate)
    )
    dipres_total_rendered = f"{facts.dipres_total_mismatch_clp:,}"
    empty_cp_rendered = "sí" if facts.dipres_has_empty_counterpart else "no"

    return (
        f"**Severidad agregada:** {aggregate_rendered}.\n\n"
        "**Razonamiento principal del consejo (cita literal):**\n\n"
        f"> {primary}\n\n"
        "**Contexto upstream (hechos):**\n"
        f"- Proveedor: RUT {supplier_rut}, año fiscal {fiscal_year}\n"
        f"- Órdenes revisadas: {facts.orders_total_reviewed} "
        f"(flagged: {facts.orders_flagged_count})\n"
        f"- Beneficiarios finales identificados: {facts.ubo_owner_count}\n"
        f"- Profundidad máxima de propiedad: {facts.ubo_path_depth_max} saltos\n"
        f"- DIPRES mismatches: {facts.dipres_mismatch_count} "
        f"(total: {dipres_total_rendered} CLP)\n"
        f"- DIPRES con contraparte vacía: {empty_cp_rendered}\n\n"
        "_La narrativa sintetizada fue reemplazada por esta versión "
        "estructurada tras fallas de fidelidad._"
    )


__all__ = [
    "CLAIM_RULES",
    "SummarizerFacts",
    "build_hard_facts_block",
    "build_structured_fallback",
    "extract_facts",
    "find_fidelity_violations",
]
