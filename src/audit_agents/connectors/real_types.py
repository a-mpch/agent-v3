"""Real-schema adapter row models.

Pydantic v2 models that alias the real upstream Postgres columns
(live-schema evidence dated 2026-04-20) onto the canonical field names
the rest of the pipeline expects:

 * ``ministries.providers``   -> :class:`RealProvider`
 * ``chilecompra.purchase_orders`` -> :class:`RealOrder`
 * ``chilecompra.tenders``    -> :class:`RealTender`
 * ``ministries.ubo_paths``   -> :class:`RealOwnershipPath`
 * ``ministries.provider_alerts`` -> :class:`RealProviderAlert`
 * ``dipres.audit_2026.fact_og1_transfers`` -> :class:`RealTransfer`
 * ``dipres.audit_2026.fact_og2_procurement`` -> :class:`RealProcurement`

Every model uses ``populate_by_name=True`` so callers can pass either
the real column name (via alias) or the canonical kwarg. ``extra='ignore'``
so rows with extra columns (``rut_source``, ``is_synthetic_rut``,
``order_ids_sample`` …) do not explode. Models are ``frozen=True`` so
they're hashable and safe to cache.

RUT normalisation is applied at validation time
(``@field_validator(..., mode='before')``), not at a connector layer, so
any consumer of a ``RealProvider`` / ``RealOwnershipPath`` /
``RealProviderAlert`` instance can trust the RUT is canonical regardless
of how it was stored upstream (dashed, dash-free, with dots …).

This module is purely types; connector methods consume these models.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from audit_agents.guards import normalize_rut

# ---------------------------------------------------------------------------
# Shared config: every real-row model wants the same knobs.
# ---------------------------------------------------------------------------

_REAL_ROW_CONFIG = ConfigDict(
    populate_by_name=True,
    extra="ignore",
    frozen=True,
)


# ---------------------------------------------------------------------------
# ministries.providers — the canonical provider row.
# ---------------------------------------------------------------------------


class RealProvider(BaseModel):
    """Row from ``ministries.providers`` mapped to our canonical Provider shape.

    Real columns are aliased so an ``asyncpg.Record`` (dict-like via
    ``.items()``) can feed straight into ``model_validate``. The RUT is
    normalised to canonical dashed form at validation time — upstream
    stores it dash-free (``79690660K``).
    """

    model_config = _REAL_ROW_CONFIG

    supplier_rut: str = Field(alias="rut")
    supplier_name: str = Field(alias="name")
    supplier_code: str | None = None
    period_year: int
    total_amount_clp: Decimal
    total_orders: int = 0
    avg_order_amount_clp: Decimal | None = None
    is_synthetic_rut: bool = False

    @field_validator("supplier_rut", mode="before")
    @classmethod
    def _normalize_rut(cls, v: str) -> str:
        return normalize_rut(v)


# ---------------------------------------------------------------------------
# chilecompra.purchase_orders — supplier_code-keyed (NOT RUT).
# ---------------------------------------------------------------------------


class RealOrder(BaseModel):
    """Row from ``chilecompra.purchase_orders``.

    Important: this table is keyed by ``supplier_code`` (Mercado Público
    internal ID), NOT RUT. RUT resolution happens via the
    ``supplier_code -> rut`` alias map in ``ministries.*``. This model
    intentionally does not carry a RUT field.
    """

    model_config = _REAL_ROW_CONFIG

    order_id: int
    order_code: str | None = None
    supplier_code: str
    supplier_name: str | None = None
    amount_clp: Decimal = Field(alias="total_amount_clp")
    created_at: date | None = None
    sent_at: date | None = None
    accepted_at: date | None = None
    org_code: str | None = None
    org_name: str | None = None
    name: str | None = None  # OC title ("Compra de …")


# ---------------------------------------------------------------------------
# chilecompra.tenders.
# ---------------------------------------------------------------------------


class RealTender(BaseModel):
    """Row from ``chilecompra.tenders``."""

    model_config = _REAL_ROW_CONFIG

    tender_id: int
    tender_code: str | None = None
    name: str | None = None
    status: str | None = None
    org_code: str | None = None
    org_name: str | None = None


# ---------------------------------------------------------------------------
# ministries.ubo_paths.
# ---------------------------------------------------------------------------


class RealOwnershipPath(BaseModel):
    """Row from ``ministries.ubo_paths``.

    Both ``provider_rut`` and ``ubo_rut`` are normalised at validation
    time; ``path_ruts`` is a JSONB array and passes through unmodified
    (it may mix formats — leave that to the caller).

    Upstream ``path_names`` is NULLABLE; real rows frequently carry NULL when
    the loader could not resolve names.
    ``path_ruts`` is NOT NULL but we apply the same coercion for
    symmetry — a defensive no-op on well-formed rows.
    """

    model_config = _REAL_ROW_CONFIG

    provider_rut: str
    ubo_rut: str
    ubo_name: str | None = None
    ubo_type: str
    path_ruts: list[str] = Field(default_factory=list)
    path_names: list[str] = Field(default_factory=list)
    path_depth: int
    effective_pct: Decimal | None = None

    @field_validator("provider_rut", "ubo_rut", mode="before")
    @classmethod
    def _normalize_rut(cls, v: str) -> str:
        return normalize_rut(v)

    @field_validator("path_ruts", "path_names", mode="before")
    @classmethod
    def _none_to_empty_list(cls, v: list[str] | None) -> list[str]:
        """JSONB NULL from upstream arrives as Python ``None``.

        The model surface is ``list[str]`` so downstream code can iterate
        without a guard; missing/NULL paths are semantically equivalent
        to an empty list for consumers.
        """
        return v if v is not None else []


# ---------------------------------------------------------------------------
# ministries.provider_alerts — pre-computed family/UBO conflicts.
# ---------------------------------------------------------------------------


class RealProviderAlert(BaseModel):
    """Row from ``ministries.provider_alerts``.

    The upstream pipeline pre-computes family + UBO conflicts (one row
    per employee link). The ``link_type`` discriminator tells us whether
    this is a family edge, an ownership edge, or an aggregate.
    """

    model_config = _REAL_ROW_CONFIG

    provider_rut: str
    provider_name: str
    period_year: int
    total_amount_clp: Decimal | None = None
    total_orders: int | None = None
    linked_person_rut: str
    linked_person_name: str | None = None
    link_type: str
    ownership_depth: int | None = None
    effective_pct: Decimal | None = None
    employee_id: int

    @field_validator("provider_rut", "linked_person_rut", mode="before")
    @classmethod
    def _normalize_rut(cls, v: str) -> str:
        return normalize_rut(v)


# ---------------------------------------------------------------------------
# dipres.audit_2026.fact_og1_transfers (subset).
# ---------------------------------------------------------------------------


class RealTransfer(BaseModel):
    """Row from ``dipres.audit_2026.fact_og1_transfers`` (subset used today).

    All date columns are nullable in the real schema — agreements can
    exist before they are signed / started / closed. ``id`` is a UUID
    surfaced as a string (we don't do UUID arithmetic; string is
    sufficient for joins).

    ``receiving_entity_rut`` is the counterpart RUT (probe-confirmed
    column); we normalise it at validation time so callers see the
    canonical dashed form regardless of how it was stored upstream
    (dashed / dash-free). NULL is preserved as ``None`` — some rows
    lack a RUT entirely (foreign entities, loader gaps).
    """

    model_config = _REAL_ROW_CONFIG

    id: str
    agreement_id: str
    transfer_name: str | None = None
    transfer_purpose: str | None = None
    agreement_signing_date: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    validity_days: int | None = None
    receiving_entity_rut: str | None = None
    receiving_entity_name: str | None = None
    total_agreement_amount_clp: Decimal | None = None
    total_paid_amount_clp: Decimal | None = None
    anio: str | None = None

    @field_validator("receiving_entity_rut", mode="before")
    @classmethod
    def _normalize_rut(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return normalize_rut(v)


# ---------------------------------------------------------------------------
# dipres.audit_2026.fact_og2_procurement.
# ---------------------------------------------------------------------------


class RealProcurement(BaseModel):
    """Row from ``dipres.audit_2026.fact_og2_procurement`` (subset used today).

    The real procurement fact table has **no RUT column** — supplier
    identity is only carried as free-text in ``payment_recipient_name``.
    Callers that need a RUT must resolve it out-of-band (via
    ``MinistriesRepo``). The model therefore does not expose a
    ``supplier_rut`` field, and the substring match that selects rows
    lives in the connector SQL, not in this row type.

    Two paid-amount columns exist upstream:

      * ``total_paid_amount`` (NUMERIC) — the legacy column from the
        original loader; present on every row.
      * ``total_paid_amount_clp`` (NUMERIC) — the CLP-normalised column
        that newer loader versions emit; may be NULL on older rows.

    We surface both so downstream consumers can pick the one they
    trust; in practice the CLP column is authoritative when populated
    (see integration tests for the preference rule).
    """

    model_config = _REAL_ROW_CONFIG

    id: str
    purchase_id: str
    purchase_modality: str | None = None
    acquisition_name: str | None = None
    contracted_product_service: str | None = None
    purchase_purpose: str | None = None
    award_resolution_number: str | None = None
    award_resolution_date: date | None = None
    purchase_order_count: int | None = None
    total_paid_amount: Decimal | None = None
    total_amount_clp: Decimal | None = None
    total_paid_amount_clp: Decimal | None = None
    award_date: date | None = None
    service_start_date: date | None = None
    service_end_date: date | None = None
    payment_recipient_name: str | None = None
    anio: str | None = None


# ---------------------------------------------------------------------------
# Dict coercion — asyncpg.Record / sqlalchemy Row / dict -> plain dict.
# ---------------------------------------------------------------------------


def coerce_record(record: Any) -> dict[str, Any]:
    """Turn any mapping-like row object into a plain ``dict``.

    ``asyncpg.Record`` exposes ``.items()`` (and ``.keys()`` /
    ``.values()``) but is NOT a ``dict`` subclass — ``isinstance(rec, dict)``
    returns ``False``, and it doesn't implement the full ``Mapping``
    protocol that pydantic looks for. The cheapest uniform adapter is
    to duck-type on ``.items()``.
    """
    if isinstance(record, dict):
        return record
    if hasattr(record, "items"):
        return dict(record.items())
    raise TypeError(f"cannot coerce {type(record).__name__} to dict")
