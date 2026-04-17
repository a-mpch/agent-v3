"""AliasRepo — app-DB allow-list lookups for DIPRES mismatch filtering.

Pre-fix the `DipresRepo.get_transfer_mismatches` SQL joined
`dipres_supplier_aliases` (an **app-owned** table) inside a DIPRES DSN
query. In production those two tables live on separate containers
(chilecompra vs. dipres), so the join raised `UndefinedTableError`.

Post-fix the alias lookups live here, against the **app DB pool**
(same pool the harness uses for `provider_jobs`, `pipeline_state`,
etc.). The DIPRES agent tool now makes two queries — cartera rows
from DIPRES via `DipresRepo`, then this module for the allow-list
filter — and merges them in Python.

Two helpers:

    is_allowed_alias(canonical_rut, counterpart_rut)   -> bool
    allowed_counterparts(canonical_rut)                -> set[str]

The predicate also treats the supplier's own RUT as allowed; callers should OR
that check alongside the alias table.
"""

from __future__ import annotations

import asyncpg


class AliasRepo:
    """Read-only wrapper over `dipres_supplier_aliases` in the app DB."""

    __slots__ = ("_pool",)

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def is_allowed_alias(
        self,
        canonical_rut: str,
        counterpart_rut: str,
    ) -> bool:
        """True iff `(canonical_rut, counterpart_rut)` is in the allow list.

        Note — this does NOT cover the "supplier pays themselves" case;
        callers MUST additionally short-circuit when
        `counterpart_rut == canonical_rut` (the self-RUT exemption).
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM dipres_supplier_aliases "
                "WHERE canonical_rut = $1 AND allowed_counterpart_rut = $2 LIMIT 1",
                canonical_rut,
                counterpart_rut,
            )
        return row is not None

    async def allowed_counterparts(self, canonical_rut: str) -> set[str]:
        """Full allow-list for `canonical_rut` as a set of RUT strings.

        Useful for batched filtering — a single query per supplier
        beats N round-trips when scanning many transfers. Empty set
        for a supplier with no allow-list entries (MVP default —
        the table ships empty per migration 001).
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT allowed_counterpart_rut FROM dipres_supplier_aliases "
                "WHERE canonical_rut = $1",
                canonical_rut,
            )
        return {r["allowed_counterpart_rut"] for r in rows}


__all__ = ["AliasRepo"]
