"""Real-data acceptance tests for :class:`DipresRepo`.

Exercises ``get_transfers_by_counterpart_real`` and
``get_procurement_by_supplier_real`` against a live DIPRES
DB (``audit_2026.fact_og1_transfers`` / ``audit_2026.fact_og2_procurement``).

Both tests do a **pre-flight query** against the raw
``dipres_real_pool`` to discover a RUT / supplier name that actually
exists in the fact tables — hardcoded IDs are fragile when upstream
data is reloaded. If the pre-flight finds nothing, the test skips
rather than hard-failing (the fact tables can be empty mid-refresh).

Gated by ``AUDIT_AGENTS_REAL_TEST=1`` at the conftest level.
"""

from __future__ import annotations

import os

import asyncpg
import pytest

from audit_agents.connectors.dipres import DipresRepo
from audit_agents.connectors.real_types import RealProcurement, RealTransfer

pytestmark = [pytest.mark.asyncio, pytest.mark.real_data]


# ---------------------------------------------------------------------------
# fact_og1_transfers — counterpart RUT filter.
# ---------------------------------------------------------------------------


async def test_get_transfers_by_counterpart_real_for_known_rut(
    dipres_real_pool: asyncpg.Pool,
) -> None:
    """For a RUT that exists in ``fact_og1_transfers``, typed rows come back.

    Pre-flight: find any row with a non-null ``receiving_entity_rut`` and
    a non-null ``anio``. Use that RUT + year pair as the test inputs.
    This is brittle against an empty table; in that case we skip.
    """
    async with dipres_real_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT receiving_entity_rut, anio
              FROM audit_2026.fact_og1_transfers
             WHERE receiving_entity_rut IS NOT NULL
               AND anio IS NOT NULL
             LIMIT 1
            """
        )
    if row is None:
        pytest.skip(
            "fact_og1_transfers has no row with both receiving_entity_rut "
            "and anio populated — cannot run counterpart test"
        )

    # anio is TEXT upstream; cast to int for the connector API.
    rut = str(row["receiving_entity_rut"])
    try:
        year = int(row["anio"])
    except (TypeError, ValueError):
        pytest.skip(f"discovered anio={row['anio']!r} is not an int-parseable year")

    repo = DipresRepo(dsn=os.environ["DIPRES_DSN"])
    await repo.connect()
    try:
        transfers = await repo.get_transfers_by_counterpart_real(rut, fiscal_year=year, limit=5)
    finally:
        await repo.close()

    # The discovered pair must yield at least one row back (we literally
    # just picked it out of the table).
    assert transfers, f"no transfers returned for pre-flight-discovered rut={rut!r} year={year}"
    assert all(isinstance(t, RealTransfer) for t in transfers)
    # Normalisation invariant: connector's output RUT, when present,
    # should equal the normalised-form match of the discovered rut.
    # (The connector filters on both dashed and dash-free forms.)
    for t in transfers:
        if t.receiving_entity_rut is not None:
            # Canonical form is dashed; strip dashes for equality against
            # the raw upstream value (which may be either form).
            assert t.receiving_entity_rut.replace("-", "") == rut.replace("-", "")


# ---------------------------------------------------------------------------
# fact_og2_procurement — name-match fallback.
# ---------------------------------------------------------------------------


async def test_get_procurement_by_supplier_real_name_match(
    dipres_real_pool: asyncpg.Pool,
) -> None:
    """Name-match substring filter returns typed RealProcurement rows.

    Pre-flight: find a ``payment_recipient_name`` that actually exists,
    and the ``anio`` of that row. Use a SUBSTRING of the name (first
    word, trimmed) so the ILIKE '%' || $name || '%' filter is exercised
    meaningfully — passing the full name would be an exact-match in
    disguise.

    ``supplier_rut`` is irrelevant to the query (name-match fallback)
    but the connector validates it for API symmetry. We pass a
    syntactically valid placeholder RUT; the normalisation helper will
    accept it regardless of whether it's real.
    """
    async with dipres_real_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT payment_recipient_name, anio
              FROM audit_2026.fact_og2_procurement
             WHERE payment_recipient_name IS NOT NULL
               AND length(payment_recipient_name) > 3
               AND anio IS NOT NULL
             LIMIT 1
            """
        )
    if row is None:
        pytest.skip(
            "fact_og2_procurement has no row with populated recipient_name + "
            "anio — cannot run name-match test"
        )

    full_name = str(row["payment_recipient_name"]).strip()
    # Take the first 4+ character token to get a discriminating substring.
    tokens = [tok for tok in full_name.split() if len(tok) >= 4]
    needle = tokens[0] if tokens else full_name

    try:
        year = int(row["anio"])
    except (TypeError, ValueError):
        pytest.skip(f"discovered anio={row['anio']!r} is not an int-parseable year")

    repo = DipresRepo(dsn=os.environ["DIPRES_DSN"])
    await repo.connect()
    try:
        procs = await repo.get_procurement_by_supplier_real(
            # Placeholder RUT for API symmetry; connector doesn't use it
            # in the name-match WHERE clause but does validate format.
            "11111111-1",
            supplier_name=needle,
            fiscal_year=year,
            limit=10,
        )
    finally:
        await repo.close()

    assert procs, (
        f"name-match on needle={needle!r} year={year} returned zero rows "
        f"(pre-flight found row with full name={full_name!r})"
    )
    assert all(isinstance(p, RealProcurement) for p in procs)
    # Case-insensitive containment check — mirrors the SQL ILIKE.
    for p in procs:
        assert p.payment_recipient_name is not None
        assert needle.lower() in p.payment_recipient_name.lower(), (
            f"row name={p.payment_recipient_name!r} does not contain "
            f"needle={needle!r} (case-insensitive)"
        )
