"""`resolve_supplier_rut` tool.

Waterfall:

    hint_verified  ->  chilecompra_exact  ->  dq_exact  ->
                       dq_fuzzy_ranked    ->  dq_prefix  ->  unresolved

Every DeQuienes call in this file acquires `ctx.context.dq_bucket`.
The chilecompra-only branch never touches the bucket because it is a
Postgres query; any branch that reaches DeQuienes does.

**Caching.** Resolutions are memoised by normalised `supplier_name` in
`ctx.context.cache` under the `supplier_rut_resolution` bucket. RUTs do
not change for existing entities; operators force re-resolution via
`DELETE` on the SQL cache row. The in-process disk cache here is additive:
production also persists into `supplier_rut_resolution_cache`.
"""

from __future__ import annotations

from typing import Any, Literal

from agents import RunContextWrapper, function_tool
from pydantic import BaseModel, Field

from audit_agents.guards import InvalidRut, validate_rut
from audit_agents.tools._failure import failure_error

# One Literal for every branch of the waterfall.
ResolutionMethod = Literal[
    "hint_verified",
    "chilecompra_exact",
    "dq_exact",
    "dq_fuzzy_ranked",
    "dq_prefix",
    "unresolved",
]


class Candidate(BaseModel):
    """One ranked candidate surfaced by `resolve_supplier_rut`."""

    rut: str
    name: str
    score: float | None = None


class SupplierRutResolution(BaseModel):
    """Result of the supplier-RUT waterfall.

    `resolved_rut` is `None` iff `method == "unresolved"`; `confidence`
    is 0.0 in that case. `candidates` is the short-list considered (max
    10) for operator-facing debugging when the auditor surfaces a
    `needs_manual_rut_linkage` job.
    """

    resolved_rut: str | None
    confidence: float = Field(ge=0.0, le=1.0)
    method: ResolutionMethod
    candidates: list[Candidate] = Field(default_factory=list)
    candidates_considered: int = 0


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


_LEGAL_SUFFIXES = (" SPA", " LTDA", " S.A.", " SA", " EIRL", " S.P.A", " LIMITADA")


def _normalize_name(name: str) -> str:
    """Uppercase + whitespace collapse while preserving suffix.

    Legal-suffix stripping is a *similarity* aid, not a query transform —
    the DeQuienes exact/fuzzy endpoints expect the full business name.
    Call `_strip_suffix(norm)` when you need the suffix-free form for
    ranking/scoring.
    """
    return " ".join(name.strip().upper().split())


def _strip_suffix(normalized: str) -> str:
    for suffix in _LEGAL_SUFFIXES:
        if normalized.endswith(suffix):
            return normalized[: -len(suffix)].rstrip()
    return normalized


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur[j] = min(cur[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[-1]


def _similarity(a: str, b: str) -> float:
    """1 - (levenshtein / max_len). 1.0 == identical, 0.0 == fully different."""
    if not a and not b:
        return 1.0
    m = max(len(a), len(b))
    return 1.0 - (_levenshtein(a, b) / m)


def _candidate_attr(cand: Any, name: str) -> Any:
    """Read `name` from a Pydantic model or a raw dict — either shape is valid."""
    if isinstance(cand, dict):
        return cand.get(name)
    return getattr(cand, name, None)


def _rank_fuzzy(
    query_norm: str, candidates: list[Any]
) -> tuple[Any | None, float, list[Candidate]]:
    """Rank candidates by suffix-stripped name similarity.

    Returns `(best_candidate, margin_over_second, ordered_list)`. A higher
    margin means stronger confidence in the top pick; `_fuzzy_ranked`
    requires margin >= 0.15.

    If candidates carry a server-side `score`, that value wins over local
    edit-distance. Production DeQuienes returns a blended score that
    may account for legal-suffix match, active status, and recent Diario
    Oficial mentions, so we prefer it when present and fall back to local
    Levenshtein only when the server score is missing.
    """
    query_key = _strip_suffix(query_norm)
    scored: list[tuple[float, Any]] = []
    for c in candidates:
        server_score = _candidate_attr(c, "score")
        if server_score is not None:
            score = float(server_score)
        else:
            name = str(_candidate_attr(c, "name") or "")
            cand_key = _strip_suffix(_normalize_name(name))
            score = _similarity(query_key, cand_key)
        scored.append((score, c))
    scored.sort(key=lambda pair: pair[0], reverse=True)

    ordered = [
        Candidate(
            rut=str(_candidate_attr(c, "rut") or ""),
            name=str(_candidate_attr(c, "name") or ""),
            score=float(score),
        )
        for score, c in scored
    ]

    if not scored:
        return None, 0.0, ordered
    if len(scored) == 1:
        return scored[0][1], scored[0][0], ordered

    margin = scored[0][0] - scored[1][0]
    return scored[0][1], margin, ordered


# ---------------------------------------------------------------------------
# The tool.
# ---------------------------------------------------------------------------


@function_tool(
    name_override="resolve_supplier_rut",
    failure_error_function=failure_error("resolve_supplier_rut"),
)
async def resolve_supplier_rut(
    ctx: RunContextWrapper[Any],
    supplier_name: str,
    rut_hint: str | None = None,
) -> SupplierRutResolution:
    """Resolve a supplier RUT from a fuzzy name.

    Args:
        supplier_name: Fuzzy name — may include legal suffix, mixed case,
            whitespace noise.
        rut_hint: Optional hint RUT; if valid and matches a DeQuienes entity
            whose name is close enough to `supplier_name`, short-circuits to
            `hint_verified` with confidence 1.0.

    Returns a `SupplierRutResolution` — never raises on resolution failure;
    unresolvable suppliers surface as `method == "unresolved"` so the
    pipeline's entry point can mark the job `needs_manual_rut_linkage`.
    """
    name_norm = _normalize_name(supplier_name)

    cache_bucket = "supplier_rut_resolution"
    cache_key = name_norm if rut_hint is None else f"{name_norm}|hint={rut_hint}"
    hit = ctx.context.cache.get(cache_bucket, cache_key)
    if hit is not None:
        return SupplierRutResolution.model_validate_json(hit)

    # ---- hint_verified ----------------------------------------------------
    # Every DeQuienes touch in this tool awaits ctx.context.dq_bucket.acquire()
    # *literally* — the AST probe (tests/tools/test_invariant_i5.py) only
    # recognises that exact shape. Aliasing through a local binding would
    # hide the acquire from the probe, which is the whole point of keeping
    # the pattern syntactic.
    if rut_hint is not None:
        try:
            validate_rut(rut_hint)
        except InvalidRut:
            rut_hint = None
        else:
            await ctx.context.dq_bucket.acquire()
            try:
                entity = await ctx.context.dequienes.entity(rut_hint)
            except Exception:
                entity = None
            if entity is not None:
                entity_name = str(_candidate_attr(entity, "name") or "")
                sim = _similarity(
                    _strip_suffix(name_norm),
                    _strip_suffix(_normalize_name(entity_name)),
                )
                if sim >= 0.70:
                    result = SupplierRutResolution(
                        resolved_rut=rut_hint,
                        confidence=1.0,
                        method="hint_verified",
                        candidates=[Candidate(rut=rut_hint, name=entity_name, score=sim)],
                        candidates_considered=1,
                    )
                    ctx.context.cache.set(
                        cache_bucket, cache_key, result.model_dump_json().encode("utf-8")
                    )
                    return result

    # ---- chilecompra_exact ------------------------------------------------
    # Route through the facade so real-mode callers get a safe ``None``
    # instead of raising on a missing relation.
    cc_rut = await ctx.context.facade.search_by_name_exact(name_norm)
    if cc_rut:
        result = SupplierRutResolution(
            resolved_rut=cc_rut,
            confidence=0.9,
            method="chilecompra_exact",
            candidates=[Candidate(rut=cc_rut, name=supplier_name, score=None)],
            candidates_considered=1,
        )
        ctx.context.cache.set(cache_bucket, cache_key, result.model_dump_json().encode("utf-8"))
        return result

    # ---- dq_exact ---------------------------------------------------------
    await ctx.context.dq_bucket.acquire()
    exact_hits = await ctx.context.dequienes.search_exact(name_norm)
    if len(exact_hits) == 1:
        only = exact_hits[0]
        result = SupplierRutResolution(
            resolved_rut=str(_candidate_attr(only, "rut") or ""),
            confidence=0.85,
            method="dq_exact",
            candidates=[
                Candidate(
                    rut=str(_candidate_attr(only, "rut") or ""),
                    name=str(_candidate_attr(only, "name") or ""),
                    score=float(_candidate_attr(only, "score") or 1.0),
                )
            ],
            candidates_considered=1,
        )
        ctx.context.cache.set(cache_bucket, cache_key, result.model_dump_json().encode("utf-8"))
        return result

    # ---- dq_fuzzy_ranked --------------------------------------------------
    await ctx.context.dq_bucket.acquire()
    fuzzy_hits = await ctx.context.dequienes.search_fuzzy(name_norm)
    best, margin, ranked = _rank_fuzzy(name_norm, fuzzy_hits)
    if best is not None and margin >= 0.15:
        # Confidence sits in 0.6..0.8 based on margin.
        confidence = max(0.6, min(0.8, 0.6 + margin))
        result = SupplierRutResolution(
            resolved_rut=str(_candidate_attr(best, "rut") or ""),
            confidence=confidence,
            method="dq_fuzzy_ranked",
            candidates=ranked,
            candidates_considered=len(ranked),
        )
        ctx.context.cache.set(cache_bucket, cache_key, result.model_dump_json().encode("utf-8"))
        return result

    # ---- dq_prefix (last resort) -----------------------------------------
    await ctx.context.dq_bucket.acquire()
    prefix_hits = await ctx.context.dequienes.search_prefix(name_norm)
    if prefix_hits:
        first = prefix_hits[0]
        result = SupplierRutResolution(
            resolved_rut=str(_candidate_attr(first, "rut") or ""),
            confidence=0.5,
            method="dq_prefix",
            candidates=[
                Candidate(
                    rut=str(_candidate_attr(c, "rut") or ""),
                    name=str(_candidate_attr(c, "name") or ""),
                    score=None,
                )
                for c in prefix_hits
            ],
            candidates_considered=len(prefix_hits),
        )
        ctx.context.cache.set(cache_bucket, cache_key, result.model_dump_json().encode("utf-8"))
        return result

    # ---- unresolved -------------------------------------------------------
    result = SupplierRutResolution(
        resolved_rut=None,
        confidence=0.0,
        method="unresolved",
        candidates=ranked,
        candidates_considered=len(ranked),
    )
    ctx.context.cache.set(cache_bucket, cache_key, result.model_dump_json().encode("utf-8"))
    return result


# Re-export the Pydantic models so downstream Phase-5 schemas.py can import
# the canonical definitions from here (avoids duplicate class declarations).
__all__ = [
    "Candidate",
    "ResolutionMethod",
    "SupplierRutResolution",
    "resolve_supplier_rut",
]
