"""DIPRES real-schema connector tests.

Exercises two new methods on ``DipresRepo`` that read the actual
``audit_2026`` schema surfaced by live-schema probing (2026-04-17):

  * ``get_transfers_by_counterpart_real(counterpart_rut, *, fiscal_year,
    limit)`` — reads ``audit_2026.fact_og1_transfers`` filtered on
    ``receiving_entity_rut`` (the probe-observed counterpart column).
    Tolerates both dashed (``79690660-K``) and dash-free (``79690660K``)
    storage using ``IN ($dashed, $dashfree)``.

  * ``get_procurement_by_supplier_real(supplier_rut, *, fiscal_year,
    limit)`` — reads ``audit_2026.fact_og2_procurement``. The real
    procurement fact table has NO RUT column, so this method falls back
    to a case-insensitive substring match on
    ``payment_recipient_name``. The ``supplier_rut`` parameter is kept
    on the signature for API symmetry with the OG1 method; callers that
    hold a name rather than a RUT resolve via
    ``MinistriesRepo.list_providers_real`` first and feed the
    canonical ``supplier_name`` through as the ``supplier_name`` kwarg.

Both methods return ``list[RealTransfer]`` / ``list[RealProcurement]``
row models that alias the real column names and normalise RUTs at
validation time.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from audit_agents.connectors.dipres import DipresRepo
from audit_agents.connectors.real_types import RealProcurement, RealTransfer

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# get_transfers_by_counterpart_real — 7 tests.
# ---------------------------------------------------------------------------


async def test_get_transfers_by_counterpart_real_filters_by_rut(
    dipres_real_dsn: str,
) -> None:
    """Provider A RUT returns only Provider A rows — never B's.

    Seed has 3 rows for counterpart 79690660-K in 2025 (plus a 2024 row
    that this test ignores via fiscal_year) and 1 row for 76086428-5.
    The filter must keep them isolated.
    """
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows_a = await repo.get_transfers_by_counterpart_real("79690660-K", fiscal_year=2025)
        rows_b = await repo.get_transfers_by_counterpart_real("76086428-5", fiscal_year=2025)
    finally:
        await repo.close()

    # Provider A has 3 rows in 2025 (the 2024 row is filtered by fiscal_year).
    assert len(rows_a) == 3
    # Provider B has 1 row in 2025.
    assert len(rows_b) == 1


async def test_get_transfers_by_counterpart_real_filters_by_fiscal_year(
    dipres_real_dsn: str,
) -> None:
    """Seed row 4 has anio=2024 — excluded when fiscal_year=2025."""
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows_2025 = await repo.get_transfers_by_counterpart_real("79690660-K", fiscal_year=2025)
        rows_2024 = await repo.get_transfers_by_counterpart_real("79690660-K", fiscal_year=2024)
    finally:
        await repo.close()

    agreement_ids_2025 = {r.agreement_id for r in rows_2025}
    assert "AGR-2024-A4" not in agreement_ids_2025
    assert len(rows_2024) == 1
    assert rows_2024[0].agreement_id == "AGR-2024-A4"


async def test_get_transfers_by_counterpart_real_normalizes_input_rut(
    dipres_real_dsn: str,
) -> None:
    """Dash-free input ``79690660K`` must resolve the same rows as ``79690660-K``.

    The seed deliberately stores one Provider A row dash-free
    (``AGR-2025-A3``). Both input spellings must see all three rows
    because the WHERE clause uses ``IN ($dashed, $dashfree)``.
    """
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows_dashed = await repo.get_transfers_by_counterpart_real("79690660-K", fiscal_year=2025)
        rows_dashfree = await repo.get_transfers_by_counterpart_real("79690660K", fiscal_year=2025)
    finally:
        await repo.close()

    assert len(rows_dashfree) == len(rows_dashed) == 3
    agreements_dashfree = sorted(r.agreement_id for r in rows_dashfree)
    agreements_dashed = sorted(r.agreement_id for r in rows_dashed)
    assert agreements_dashfree == agreements_dashed
    # The dash-free-stored row is reachable via either input form.
    assert "AGR-2025-A3" in agreements_dashed


async def test_get_transfers_by_counterpart_real_orders_deterministically(
    dipres_real_dsn: str,
) -> None:
    """Stable ordering (agreement_signing_date ASC, agreement_id ASC).

    Deterministic order matters because the top-N slice ends up in the
    LLM evidence pack and prompt determinism across runs requires a
    stable sort key — signing date first, agreement_id as tie-breaker.
    """
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_transfers_by_counterpart_real("79690660-K", fiscal_year=2025)
    finally:
        await repo.close()

    # Seed signing dates: A1=2025-01-05, A2=2025-03-05, A3=2025-06-05.
    assert [r.agreement_id for r in rows] == ["AGR-2025-A1", "AGR-2025-A2", "AGR-2025-A3"]


async def test_get_transfers_by_counterpart_real_respects_limit(
    dipres_real_dsn: str,
) -> None:
    """limit=2 caps the result set to the first two ordered rows."""
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_transfers_by_counterpart_real("79690660-K", fiscal_year=2025, limit=2)
    finally:
        await repo.close()

    assert len(rows) == 2
    # With the deterministic order, the top-2 are A1 and A2.
    assert [r.agreement_id for r in rows] == ["AGR-2025-A1", "AGR-2025-A2"]


async def test_get_transfers_by_counterpart_real_returns_real_transfer_shape(
    dipres_real_dsn: str,
) -> None:
    """Rows validate as ``RealTransfer`` with real columns aliased through."""
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_transfers_by_counterpart_real("79690660-K", fiscal_year=2025, limit=1)
    finally:
        await repo.close()

    assert len(rows) == 1
    row = rows[0]
    assert isinstance(row, RealTransfer)
    assert row.agreement_id == "AGR-2025-A1"
    assert row.transfer_name == "Convenio A Grande"
    # id is a UUID surfaced as a string.
    assert isinstance(row.id, str)
    assert row.id == "11111111-1111-1111-1111-111111110001"


async def test_get_transfers_by_counterpart_real_returns_empty_for_unknown(
    dipres_real_dsn: str,
) -> None:
    """Unknown RUT -> empty list (not an error)."""
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        # 96929960-7 is a valid RUT but has no seeded rows.
        rows = await repo.get_transfers_by_counterpart_real("96929960-7", fiscal_year=2025)
    finally:
        await repo.close()

    assert rows == []


# ---------------------------------------------------------------------------
# get_procurement_by_supplier_real — 7 tests.
#
# The procurement fact table has NO RUT column; the method accepts the
# supplier RUT for API symmetry but delegates matching to a
# case-insensitive substring on ``payment_recipient_name`` (passed in
# via the ``supplier_name`` kwarg). Tests exercise the name-match path.
# ---------------------------------------------------------------------------


async def test_get_procurement_by_supplier_real_filters_by_name(
    dipres_real_dsn: str,
) -> None:
    """Name 'ACME' returns only ACME rows — never BETA's.

    Seed has 3 'ACME'-matching rows in 2025 (one with lowercase
    ``acme s.a.`` to exercise ILIKE case-insensitivity) and 1 'BETA
    SPA' row.
    """
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows_acme = await repo.get_procurement_by_supplier_real(
            "79690660-K", supplier_name="ACME", fiscal_year=2025
        )
        rows_beta = await repo.get_procurement_by_supplier_real(
            "76086428-5", supplier_name="BETA", fiscal_year=2025
        )
    finally:
        await repo.close()

    assert len(rows_acme) == 3
    # Case-insensitive substring match catches 'acme s.a.' too.
    recipients_acme = {r.payment_recipient_name for r in rows_acme}
    assert "acme s.a." in recipients_acme
    assert len(rows_beta) == 1
    assert rows_beta[0].payment_recipient_name == "BETA SPA"


async def test_get_procurement_by_supplier_real_filters_by_fiscal_year(
    dipres_real_dsn: str,
) -> None:
    """Seed has 1 ACME row with anio=2024 — excluded when fiscal_year=2025."""
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows_2025 = await repo.get_procurement_by_supplier_real(
            "79690660-K", supplier_name="ACME", fiscal_year=2025
        )
        rows_2024 = await repo.get_procurement_by_supplier_real(
            "79690660-K", supplier_name="ACME", fiscal_year=2024
        )
    finally:
        await repo.close()

    purchase_ids_2025 = {r.purchase_id for r in rows_2025}
    assert "OC-2024-P4" not in purchase_ids_2025
    assert len(rows_2024) == 1
    assert rows_2024[0].purchase_id == "OC-2024-P4"


async def test_get_procurement_by_supplier_real_normalizes_input_rut(
    dipres_real_dsn: str,
) -> None:
    """RUT normalisation succeeds for both dashed and dash-free inputs.

    The RUT itself isn't used in the WHERE clause (the fact table has
    no RUT column), but the input must still flow through
    ``normalize_rut`` so the public API is consistent with OG1. Passing
    a dashed RUT, a dash-free RUT, and a dotted RUT must all succeed
    without raising and return the same row set.
    """
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows_dashed = await repo.get_procurement_by_supplier_real(
            "79690660-K", supplier_name="ACME", fiscal_year=2025
        )
        rows_dashfree = await repo.get_procurement_by_supplier_real(
            "79690660K", supplier_name="ACME", fiscal_year=2025
        )
        rows_dotted = await repo.get_procurement_by_supplier_real(
            "79.690.660-K", supplier_name="ACME", fiscal_year=2025
        )
    finally:
        await repo.close()

    assert len(rows_dashed) == len(rows_dashfree) == len(rows_dotted) == 3
    ids_dashed = sorted(r.purchase_id for r in rows_dashed)
    assert sorted(r.purchase_id for r in rows_dashfree) == ids_dashed
    assert sorted(r.purchase_id for r in rows_dotted) == ids_dashed


async def test_get_procurement_by_supplier_real_orders_deterministically(
    dipres_real_dsn: str,
) -> None:
    """Stable ordering (award_date ASC, purchase_id ASC).

    Deterministic order is required for LLM prompt determinism — the
    same RUT in the same year must always surface the same rows in the
    same sequence across runs.
    """
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_procurement_by_supplier_real(
            "79690660-K", supplier_name="ACME", fiscal_year=2025
        )
    finally:
        await repo.close()

    # Seed award_dates cover three ascending 2025 purchase-order fixtures.
    assert [r.purchase_id for r in rows] == ["OC-2025-P1", "OC-2025-P2", "OC-2025-P3"]


async def test_get_procurement_by_supplier_real_respects_limit(
    dipres_real_dsn: str,
) -> None:
    """limit=2 caps to the first two ordered rows."""
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_procurement_by_supplier_real(
            "79690660-K", supplier_name="ACME", fiscal_year=2025, limit=2
        )
    finally:
        await repo.close()

    assert len(rows) == 2
    assert [r.purchase_id for r in rows] == ["OC-2025-P1", "OC-2025-P2"]


async def test_get_procurement_by_supplier_real_returns_real_procurement_shape(
    dipres_real_dsn: str,
) -> None:
    """Rows validate as ``RealProcurement`` with real columns aliased through."""
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_procurement_by_supplier_real(
            "79690660-K", supplier_name="ACME", fiscal_year=2025, limit=1
        )
    finally:
        await repo.close()

    assert len(rows) == 1
    row = rows[0]
    assert isinstance(row, RealProcurement)
    assert row.purchase_id == "OC-2025-P1"
    assert row.acquisition_name == "Adquisición grande"
    assert row.payment_recipient_name == "ACME SA"
    assert row.total_paid_amount_clp == Decimal("90000000.00")
    # id is a UUID surfaced as a string.
    assert isinstance(row.id, str)
    assert row.id == "33333333-3333-3333-3333-333333330001"


async def test_get_procurement_by_supplier_real_returns_empty_for_unknown(
    dipres_real_dsn: str,
) -> None:
    """Unknown supplier name -> empty list (not an error)."""
    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        rows = await repo.get_procurement_by_supplier_real(
            "79690660-K", supplier_name="SUPPLIER-DOES-NOT-EXIST", fiscal_year=2025
        )
    finally:
        await repo.close()

    assert rows == []
