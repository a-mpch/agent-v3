"""Tests for real-schema adapter row models.

These types adapt real upstream Postgres columns (live-schema evidence
dated 2026-04-20) to the canonical Pydantic shapes the rest of the
pipeline consumes. Keys requirements:

 * Field aliasing so ``model_validate`` can eat an ``asyncpg.Record``
   dict-like directly (e.g. real column ``rut`` -> canonical
   ``supplier_rut``).
 * ``populate_by_name=True`` so existing call sites using the canonical
   kwargs keep working.
 * RUT normalisation at validation time (``@field_validator``) —
   downstream code must be able to trust that any ``RealProvider``
   instance carries a canonical RUT even when the upstream stored the
   dash-free form (e.g. ``79690660K``).
  * ``extra='ignore'`` so real rows with extra columns (``rut_source``,
    ``is_synthetic_rut``, ``order_ids_sample`` …) do not explode.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from audit_agents.connectors.real_types import (
    RealOrder,
    RealOwnershipPath,
    RealProvider,
    RealProviderAlert,
    RealTender,
    RealTransfer,
    coerce_record,
)

# ---------------------------------------------------------------------------
# RealProvider — ministries.providers adapter.
# ---------------------------------------------------------------------------


def test_real_provider_validates_from_real_column_names() -> None:
    """Real ministries.providers row feeds straight in via aliases.

    The real table stores RUT without dashes (``79690660K``). The
    validator must normalise to ``79690660-K``.
    """
    row = {
        "rut": "79690660K",
        "name": "ACME SA",
        "supplier_code": "12345",
        "period_year": 2025,
        "total_amount_clp": Decimal("1000000"),
    }
    provider = RealProvider.model_validate(row)
    assert provider.supplier_rut == "79690660-K"
    assert provider.supplier_name == "ACME SA"
    assert provider.supplier_code == "12345"
    assert provider.period_year == 2025
    assert provider.total_amount_clp == Decimal("1000000")


def test_real_provider_accepts_canonical_names_too() -> None:
    """populate_by_name=True: canonical kwargs keep working."""
    provider = RealProvider(
        supplier_rut="79690660-K",
        supplier_name="ACME SA",
        period_year=2025,
        total_amount_clp=Decimal("1000000"),
    )
    assert provider.supplier_rut == "79690660-K"
    assert provider.supplier_name == "ACME SA"


def test_real_provider_rut_with_dots_normalized() -> None:
    row = {
        "rut": "79.690.660-K",
        "name": "ACME SA",
        "period_year": 2025,
        "total_amount_clp": Decimal("1000000"),
    }
    provider = RealProvider.model_validate(row)
    assert provider.supplier_rut == "79690660-K"


def test_real_provider_extra_columns_ignored() -> None:
    """rut_source, is_synthetic_rut, order_ids_sample … must not explode."""
    row = {
        "rut": "79690660K",
        "name": "ACME SA",
        "supplier_code": "12345",
        "period_year": 2025,
        "total_amount_clp": Decimal("1000000"),
        "total_orders": 7,
        "avg_order_amount_clp": Decimal("142857"),
        "first_order_date": date(2025, 1, 1),
        "last_order_date": date(2025, 12, 31),
        "participated_tenders": 10,
        "awarded_tenders": 3,
        "order_ids_sample": [1, 2, 3],
        "lic_ids": [],
        "rut_source": "oc",
        "is_synthetic_rut": False,
    }
    provider = RealProvider.model_validate(row)
    assert provider.supplier_rut == "79690660-K"
    assert provider.total_orders == 7
    assert provider.is_synthetic_rut is False
    # Extra fields that aren't declared must be silently dropped.
    assert not hasattr(provider, "rut_source")
    assert not hasattr(provider, "order_ids_sample")


# ---------------------------------------------------------------------------
# RealOrder — chilecompra.purchase_orders adapter.
# ---------------------------------------------------------------------------


def test_real_order_validates_from_chilecompra_shape() -> None:
    """purchase_orders is supplier_code-keyed (NOT RUT). amount is aliased."""
    row = {
        "order_id": 1,
        "order_code": "OC-2025-1",
        "supplier_code": "12345",
        "supplier_name": "ACME SA",
        "total_amount_clp": Decimal("50000"),
        "created_at": date(2025, 5, 10),
        "sent_at": date(2025, 5, 12),
        "accepted_at": date(2025, 5, 15),
        "org_code": "AC01",
        "org_name": "Min X",
        "name": "Compra de insumos",
    }
    order = RealOrder.model_validate(row)
    assert order.order_id == 1
    assert order.supplier_code == "12345"
    assert order.amount_clp == Decimal("50000")
    assert order.org_code == "AC01"
    assert order.name == "Compra de insumos"


def test_real_order_optional_fields_default_to_none() -> None:
    row = {
        "order_id": 2,
        "supplier_code": "99999",
        "total_amount_clp": Decimal("0"),
    }
    order = RealOrder.model_validate(row)
    assert order.order_code is None
    assert order.supplier_name is None
    assert order.created_at is None
    assert order.org_code is None


# ---------------------------------------------------------------------------
# RealTender — chilecompra.tenders adapter.
# ---------------------------------------------------------------------------


def test_real_tender_minimal_fields() -> None:
    row = {
        "tender_id": 42,
        "tender_code": "500-1-LP25",
        "name": "Licitación de ejemplo",
        "status": "awarded",
        "org_code": "AC01",
        "org_name": "Min X",
    }
    tender = RealTender.model_validate(row)
    assert tender.tender_id == 42
    assert tender.tender_code == "500-1-LP25"
    assert tender.status == "awarded"


# ---------------------------------------------------------------------------
# RealOwnershipPath — ministries.ubo_paths adapter.
# ---------------------------------------------------------------------------


def test_real_ownership_path_normalizes_both_ruts() -> None:
    """Both RUT fields must be normalised; dash-free inputs accepted."""
    row = {
        "provider_rut": "79690660K",
        "ubo_rut": "1000005k",
        "ubo_name": "Juan Pérez",
        "ubo_type": "person",
        "path_ruts": ["79690660-K", "1000005-K"],
        "path_names": ["ACME SA", "Juan Pérez"],
        "path_depth": 2,
        "effective_pct": Decimal("100.00"),
    }
    ubo = RealOwnershipPath.model_validate(row)
    assert ubo.provider_rut == "79690660-K"
    assert ubo.ubo_rut == "1000005-K"
    assert ubo.ubo_type == "person"
    assert ubo.path_depth == 2
    assert ubo.effective_pct == Decimal("100.00")


def test_real_ownership_path_empty_paths_default() -> None:
    row = {
        "provider_rut": "79690660-K",
        "ubo_rut": "1000005-K",
        "ubo_type": "person",
        "path_depth": 1,
    }
    ubo = RealOwnershipPath.model_validate(row)
    assert ubo.path_ruts == []
    assert ubo.path_names == []
    assert ubo.effective_pct is None


# ---------------------------------------------------------------------------
# RealProviderAlert — ministries.provider_alerts adapter.
# ---------------------------------------------------------------------------


def test_real_provider_alert_structure() -> None:
    """Full construct — each field round-trips; RUTs normalised."""
    row = {
        "provider_rut": "79690660K",
        "provider_name": "ACME SA",
        "period_year": 2025,
        "total_amount_clp": Decimal("1000000"),
        "total_orders": 7,
        "linked_person_rut": "1000005k",
        "linked_person_name": "Juan Pérez",
        "link_type": "family",
        "ownership_depth": 2,
        "effective_pct": Decimal("50.00"),
        "employee_id": 42,
    }
    alert = RealProviderAlert.model_validate(row)
    assert alert.provider_rut == "79690660-K"
    assert alert.linked_person_rut == "1000005-K"
    assert alert.link_type == "family"
    assert alert.ownership_depth == 2
    assert alert.effective_pct == Decimal("50.00")
    assert alert.employee_id == 42
    assert alert.provider_name == "ACME SA"


# ---------------------------------------------------------------------------
# RealTransfer — dipres.audit_2026.fact_og1_transfers adapter.
# ---------------------------------------------------------------------------


def test_real_transfer_handles_nullable_dates() -> None:
    """All date columns are nullable in the real schema."""
    row = {
        "id": "abc-123-uuid",
        "agreement_id": "AGR-2025-1",
        "transfer_name": None,
        "transfer_purpose": None,
        "agreement_signing_date": None,
        "start_date": None,
        "end_date": None,
        "validity_days": None,
    }
    transfer = RealTransfer.model_validate(row)
    assert transfer.id == "abc-123-uuid"
    assert transfer.agreement_id == "AGR-2025-1"
    assert transfer.agreement_signing_date is None
    assert transfer.start_date is None
    assert transfer.end_date is None
    assert transfer.validity_days is None


def test_real_transfer_with_all_dates_populated() -> None:
    row = {
        "id": "abc-123-uuid",
        "agreement_id": "AGR-2025-1",
        "transfer_name": "Transfer foo",
        "transfer_purpose": "bar",
        "agreement_signing_date": date(2025, 1, 1),
        "start_date": date(2025, 2, 1),
        "end_date": date(2025, 12, 31),
        "validity_days": 334,
    }
    transfer = RealTransfer.model_validate(row)
    assert transfer.transfer_name == "Transfer foo"
    assert transfer.validity_days == 334
    assert transfer.start_date == date(2025, 2, 1)


# ---------------------------------------------------------------------------
# coerce_record helper.
# ---------------------------------------------------------------------------


def test_coerce_record_from_dict() -> None:
    d = {"rut": "79690660-K", "name": "ACME"}
    assert coerce_record(d) == d


def test_coerce_record_from_mock_asyncpg_record() -> None:
    """asyncpg.Record exposes .items() but is not a dict subclass."""

    class FakeRecord:
        def __init__(self, pairs: list[tuple[str, object]]) -> None:
            self._pairs = pairs

        def items(self) -> list[tuple[str, object]]:
            return list(self._pairs)

    record = FakeRecord([("rut", "79690660-K"), ("name", "ACME")])
    out = coerce_record(record)
    assert out == {"rut": "79690660-K", "name": "ACME"}


def test_coerce_record_raises_on_unknown_type() -> None:
    with pytest.raises(TypeError):
        coerce_record(42)  # type: ignore[arg-type]
