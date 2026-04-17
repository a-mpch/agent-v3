"""Safety markers for summarizer output.

Before any audit narrative crosses the trust boundary to a human auditor
(the read API, the CLI `results` command, any export), the summarizer
stage stamps the output with two guardrails:

1. **AI-draft marker** — every narrative is prepended with a Spanish
   disclaimer so downstream readers cannot mistake it for human-authored
   prose. The marker lives at the TOP of the narrative so any terminal
   or API client truncating at N characters still sees it.

2. **Refused-output mode** — when the council did not land a confident
   verdict, the narrative is replaced with a deterministic refusal
   string. The structured fields (`supplier_rut`, `fiscal_year`,
   `aggregate_severity=UNDETERMINED`, `audit_run_id`) stay correct;
   only the prose is overridden so the LLM cannot volunteer speculative
   allegations about real companies even after RUT whitelisting.

Confidence proxy — `has_sufficient_evidence` is deterministic (no tunable
thresholds, no probabilities): a verdict is acceptable iff the aggregate
severity is not UNDETERMINED AND at least 2 of the 3 round-2 opinions
landed a real (non-UNDETERMINED) severity. This matches the same "2 of
3 valid round-2 opinions" rule the council aggregator itself uses to decide
whether to produce a real aggregate at all (see
`council.runner.aggregate_round2`).

This module is a pure transform on the summarizer's *output* —
it does NOT re-run any LLM call and does NOT affect the council
aggregation or the pipeline_state UPSERT shape.
"""

from __future__ import annotations

from audit_agents.schemas import CouncilVerdict, ProviderProfile, Severity

# ---------------------------------------------------------------------------
# Marker / refusal strings — Spanish-language copy is LOAD-BEARING. The
# auditor UI and any translation layer match on these literals.
# ---------------------------------------------------------------------------

AI_DRAFT_MARKER_ES: str = (
    "**[BORRADOR GENERADO POR IA — requiere revisión de auditor humano antes de divulgación]**"
)

REFUSED_OUTPUT_ES: str = (
    "INSUFFICIENT_EVIDENCE: El consejo no alcanzó un veredicto con "
    "evidencia suficiente para un resumen significativo. Este proveedor "
    "requiere revisión manual por un auditor humano antes de cualquier "
    "decisión. Severidad agregada: UNDETERMINED. Véase pipeline_state "
    "para los registros de cada etapa."
)

# Minimum number of round-2 opinions that must carry a real (non-UNDETERMINED)
# severity for the narrative to be allowed to contain analytical prose.
MIN_VALID_R2_OPINIONS: int = 2


def has_sufficient_evidence(verdict: CouncilVerdict) -> bool:
    """True iff the council produced a confident, real-severity verdict.

    Two conjunctive conditions:

      1. `aggregate_severity != UNDETERMINED` — the council reached
         consensus at all.
      2. At least `MIN_VALID_R2_OPINIONS` (= 2) of the three round-2
         opinions carry a real severity (not UNDETERMINED). Round-1
         opinions do NOT count — the aggregation rule is median-of-round-2.

    Deterministic; no tunable threshold; no probability field.
    """
    if verdict.aggregate_severity == Severity.UNDETERMINED:
        return False
    valid_r2 = [
        op for op in verdict.opinions if op.round == 2 and op.severity != Severity.UNDETERMINED
    ]
    return len(valid_r2) >= MIN_VALID_R2_OPINIONS


def apply_safety_envelope(profile: ProviderProfile, verdict: CouncilVerdict) -> ProviderProfile:
    """Return a new `ProviderProfile` with the safety envelope applied.

    - Low-evidence verdicts (`has_sufficient_evidence` False) → narrative
      replaced with `AI_DRAFT_MARKER_ES` + `REFUSED_OUTPUT_ES`. Any
      speculative prose the LLM produced is discarded.
    - Otherwise → narrative prepended with `AI_DRAFT_MARKER_ES`; the
      original content is preserved verbatim.
    - All non-narrative fields (supplier_rut, supplier_name, fiscal_year,
      aggregate_severity, evidence_refs, recommended_actions) round-trip
      unchanged. The caller is responsible for any further structured-
      field overrides (e.g. council aggregate force-write) BEFORE or
      AFTER this call — the envelope commutes with any `model_copy`
      on the structured fields.

    Pure — the input `profile` is never mutated. Returns a new instance
    on every call.

    M4 — idempotent: applying the envelope to an already-stamped profile
    returns the same profile unchanged (marker not doubled). The check
    uses ``profile.narrative.startswith(AI_DRAFT_MARKER_ES)`` as the
    idempotency marker.

    M7 — the refusal branch increments the
    ``audit_agents_safety_refused_total`` counter so operators can alert
    when refusal rates spike (a reliability / model-availability signal).
    """
    if profile.narrative.startswith(AI_DRAFT_MARKER_ES):
        # Already enveloped — no-op. Return the same profile object so
        # downstream identity checks still work.
        return profile
    if has_sufficient_evidence(verdict):
        new_narrative = f"{AI_DRAFT_MARKER_ES}\n\n{profile.narrative}"
    else:
        new_narrative = f"{AI_DRAFT_MARKER_ES}\n\n{REFUSED_OUTPUT_ES}"
        # Lazy-import to keep the module free of a top-level obs dep.
        # Matches the pattern in the connector modules' query-duration
        # hook — defensive only; any failure here must not break the
        # pipeline's audit output.
        try:
            from audit_agents.obs import metrics as _obs_metrics

            _obs_metrics.increment_safety_envelope_refused()
        except Exception:  # pragma: no cover - defensive only
            pass
    return profile.model_copy(update={"narrative": new_narrative})


__all__ = [
    "AI_DRAFT_MARKER_ES",
    "MIN_VALID_R2_OPINIONS",
    "REFUSED_OUTPUT_ES",
    "apply_safety_envelope",
    "has_sufficient_evidence",
]
