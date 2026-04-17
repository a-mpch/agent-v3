"""Anti-hallucination helpers for the summarizer stage.

Three pure functions, no I/O. The pipeline runner composes them to
catch phantom RUTs the LLM invents when summarising the upstream stage
outputs:

- `extract_ruts_from_text(narrative)` -> set[str]
    Regex-scan a Spanish audit narrative for Chilean-RUT-shaped
    substrings. Canonicalises dots out and up-cases the check digit
    so the result set lines up with `guards.normalize_rut`'s output.

- `build_rut_whitelist(...)` -> set[str]
    Collect every RUT that is LEGITIMATELY cited somewhere upstream:
    the job's supplier, UBO owners + family conflicts, DIPRES mismatch
    counterparts, and whatever the council reasoning text already
    referenced. Each entry passes through `normalize_rut` so invalid
    check-digit RUTs in upstream data are silently dropped rather than
    poisoning the whitelist.

- `find_extraneous_ruts(narrative, whitelist)` -> set[str]
    Set subtraction: narrative_ruts - whitelist. An empty return value
    means the narrative is clean; a populated return value is what the
    corrective retry prompt references.
"""

from __future__ import annotations

import re
from typing import Any

# Match a RUT *shape*: 7-8 body digits (optionally dotted as N.NNN.NNN),
# a dash, then a single check digit (0-9 or K/k). We intentionally do
# NOT validate the check digit at the regex level — we want to *find*
# phantom RUTs that have a wrong DV, because those are the ones the LLM
# is most likely to invent.
RUT_PATTERN = re.compile(r"\b(\d{1,2}(?:[.]?\d{3}){1,2}-[\dKk])\b")


def extract_ruts_from_text(text: str) -> set[str]:
    """Extract every RUT-shaped substring from `text`.

    Returns canonical forms (no dots, uppercase DV) so the set lines up
    with `guards.normalize_rut` output. Non-RUT numeric noise (years,
    phone numbers, plain integers) is skipped because the pattern
    requires a body-dash-DV shape with DV in {0-9, K, k}.
    """
    found: set[str] = set()
    if not text:
        return found
    for match in RUT_PATTERN.findall(text):
        canonical = match.replace(".", "").upper()
        found.add(canonical)
    return found


def build_rut_whitelist(
    *,
    job_supplier_rut: str,
    orders: Any,  # OrderAnalysis
    ubo: Any,  # UboReport
    transfers: Any,  # TransferReport
    verdict: Any,  # CouncilVerdict
) -> set[str]:
    """Build the whitelist of RUTs the summarizer narrative may legitimately cite.

    An entry lands in the whitelist iff it:
      1. Is the job's supplier_rut (always — the RUT under audit).
      2. Is a UBO owner RUT.
      3. Is a UBO family-conflict `employee_rut` or `family_rut`.
      4. Is a DIPRES transfer-mismatch `counterpart_rut` (expected or actual).
      5. Is an order-analyser `FlaggedOrder` field (defensive — current
         schema does not expose a RUT field on FlaggedOrder but we keep
         the hook for forward-compat).
      6. Appears in any council opinion's `reasoning` text (RUTs the
         council already cited are obviously legitimate to repeat).

    Every inbound string is funneled through `normalize_rut`; a
    malformed check digit raises, and we swallow the exception to drop
    that entry — the whitelist is conservative by design.
    """
    from audit_agents.guards import normalize_rut

    whitelist: set[str] = set()

    def _add(candidate: Any) -> None:
        if not candidate or not isinstance(candidate, str):
            return
        try:
            whitelist.add(normalize_rut(candidate))
        except Exception:
            # Malformed or check-digit mismatch — silently drop.
            return

    _add(job_supplier_rut)

    # Orders — future-proof scan; current schema has no RUT on FlaggedOrder.
    for flagged in getattr(orders, "flagged", []) or []:
        for attr in ("supplier_rut", "buyer_rut", "counterpart_rut"):
            _add(getattr(flagged, attr, None))

    # UBO — owner RUTs + family-conflict bridges.
    for owner in getattr(ubo, "owners", []) or []:
        _add(getattr(owner, "rut", None))
    for conflict in getattr(ubo, "family_conflicts", []) or []:
        _add(getattr(conflict, "employee_rut", None))
        _add(getattr(conflict, "family_rut", None))

    # DIPRES mismatches.
    for mismatch in getattr(transfers, "mismatches", []) or []:
        _add(getattr(mismatch, "counterpart_rut", None))
        _add(getattr(mismatch, "expected_counterpart_rut", None))
        _add(getattr(mismatch, "actual_counterpart_rut", None))
        _add(getattr(mismatch, "supplier_rut", None))

    # Council reasoning — extract any RUT the council already wrote.
    for op in getattr(verdict, "opinions", []) or []:
        reasoning = getattr(op, "reasoning", "") or ""
        whitelist |= extract_ruts_from_text(reasoning)

    return whitelist


def find_extraneous_ruts(narrative: str, whitelist: set[str]) -> set[str]:
    """Return the set of RUTs in `narrative` that are NOT in `whitelist`.

    Empty return == narrative is clean. Non-empty == the summarizer
    fabricated at least one RUT and the caller should trigger a
    corrective retry (Fix 4 of the anti-hallucination sweep).
    """
    found = extract_ruts_from_text(narrative)
    return found - whitelist


__all__ = [
    "RUT_PATTERN",
    "build_rut_whitelist",
    "extract_ruts_from_text",
    "find_extraneous_ruts",
]
