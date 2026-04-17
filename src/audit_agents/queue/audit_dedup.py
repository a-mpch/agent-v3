"""Identify RUTs already present in audit_results for a given fiscal year.

Supports the CLI's ``--skip-audited`` flag without coupling the queue-ops
module to the lineage layer. Kept intentionally small — a single helper
that returns a canonical-dashed set for Python-side membership checks.

The ``SKIP_AUDITED_OVERSAMPLE_FACTOR`` constant is exported for reuse at
the CLI layer so the oversample factor stays defined in one place.
"""

from __future__ import annotations

import asyncpg

from audit_agents.guards import normalize_rut

# ---------------------------------------------------------------------------
# Oversample factor for the CLI's --skip-audited path.
#
# When the operator asks for N unaudited providers we fetch 3N from the
# top-N ranker and filter in Python. 3x is deliberately conservative:
# after a few real-data drains the already-audited ratio converges to
# something close to N/(N+incoming) so 3x covers the pathological case
# where the audited set sits at the top of the rank list. Bumping this
# constant is cheap (one SQL fetch, all in memory); we prefer an
# occasional "insufficient unaudited" warning over an open-ended
# ranker query.
# ---------------------------------------------------------------------------
SKIP_AUDITED_OVERSAMPLE_FACTOR: int = 3


async def audited_ruts(pool: asyncpg.Pool, *, fiscal_year: int) -> set[str]:
    """Return the set of canonical-form supplier_ruts that already have an
    audit_results row for the given fiscal_year.

    RUTs are normalised to canonical dashed form (matches
    ``guards.normalize_rut``) so set-membership checks work regardless of
    upstream storage format. A row whose ``supplier_rut`` cannot be
    normalised (malformed / empty) is preserved in its raw form as a
    defensive fallback — the helper MUST NOT drop data; the caller's
    set-membership check will simply miss a malformed row (which is the
    safer default: a malformed RUT won't match a well-formed CLI query).
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT supplier_rut FROM audit_results WHERE fiscal_year = $1",
            fiscal_year,
        )
    out: set[str] = set()
    for row in rows:
        raw = row["supplier_rut"]
        if not raw:
            continue
        try:
            out.add(normalize_rut(raw))
        except Exception:
            # Defensive: keep unparseable RUT in raw form so it at least
            # shows up in operator logs rather than vanishing silently.
            out.add(str(raw))
    return out


__all__ = ["SKIP_AUDITED_OVERSAMPLE_FACTOR", "audited_ruts"]
