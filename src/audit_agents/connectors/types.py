"""Pydantic row + response types for the connector layer."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class _DeQuienesModel(BaseModel):
    """Base for DeQuienes response rows.

    `populate_by_name=True` means `Field(alias=...)` coexists with the
    Python attribute name — both `model_validate({"name": ...})` and
    `model_validate({"NOMBRE": ...})` land on the same `name` attribute.
    `extra="ignore"` defends against the upstream API adding new fields
    mid-flight (we log via mypy, but runtime stays liberal).
    Frozen, so tools that return these to LLMs can't mutate cached rows.
    """

    model_config = ConfigDict(frozen=True, populate_by_name=True, extra="ignore")


class _DeQuienesModelPermissive(BaseModel):
    """Permissive variant — ``extra="allow"`` keeps unknown fields.

    Used by entity / edge / page models where the live API payload is
    rich (32-dim embedding vectors, invoice timelines, polymorphic
    ``information_source`` blobs) and we want round-trip fidelity for
    the LLM without pinning every sub-field.
    """

    model_config = ConfigDict(frozen=True, populate_by_name=True, extra="allow")


# ---------------------------------------------------------------------------
# Chilecompra row models.
# ---------------------------------------------------------------------------


class Provider(_FrozenModel):
    supplier_rut: str
    supplier_name: str
    total_amount_clp: int
    order_count: int


class Order(_FrozenModel):
    order_id: str
    supplier_rut: str
    supplier_name: str
    buyer_rut: str
    buyer_name: str
    amount_clp: int
    fiscal_year: int


class Tender(_FrozenModel):
    tender_id: str
    buyer_rut: str
    title: str
    fiscal_year: int
    awarded_to_rut: str | None = None
    awarded_amount_clp: int | None = None


class Contract(_FrozenModel):
    contract_id: str
    supplier_rut: str
    fiscal_year: int
    amount_clp: int


class AnomalyCandidate(_FrozenModel):
    order_id: str
    supplier_rut: str
    anomaly_code: str
    anomaly_reason: str | None = None
    confidence: float | None = None
    fiscal_year: int


# ---------------------------------------------------------------------------
# Ministries row models.
# ---------------------------------------------------------------------------


class OwnershipPath(_FrozenModel):
    supplier_rut: str
    owner_rut: str
    owner_name: str | None = None
    role: str
    ownership_pct: float | None = None
    hops: int
    path_description: str


class FamilyConflictRow(_FrozenModel):
    family_rut: str
    provider_rut: str
    employee_rut: str
    employee_name: str | None = None
    employee_org: str | None = None
    relationship: str
    path_description: str


# ---------------------------------------------------------------------------
# DIPRES row models.
# ---------------------------------------------------------------------------


class Transfer(_FrozenModel):
    document_id: str
    purchase_order_id: str | None
    counterpart_rut: str
    amount_clp: int
    transfer_date: str
    cartera_source: str
    fiscal_year: int


class TransferMismatchRow(_FrozenModel):
    document_id: str
    expected_counterpart_rut: str
    actual_counterpart_rut: str
    amount_clp: int
    transfer_date: str


# ---------------------------------------------------------------------------
# DeQuienes response models — live-API aligned.
#
# The live ``https://dequienes.cl/api`` payloads nest the interesting
# fields under a ``fields`` key and use ``source``/``target``/``label``
# for graph edges. See ``reports/real-drain-03aec141/_dq_raw.jsonl`` for
# the captured ground truth.
#
# We expose:
# * ``DeQuienesEntityFields`` — the inner ``fields.*`` blob.
# * ``DeQuienesEntity`` — top-level ``{id, fields, pathId}`` envelope
#   with convenience ``@property`` accessors for ``.rut``/``.name``/
#   ``.entity_kind`` so pre-PR callers keep working.
# * ``DeQuienesEdge`` — the new live-shape edge row
#   (``source``/``target``/``label``/``information_source``).
# * ``DeQuienesGraph`` — ``{pathCount, relationships, entityNames}`` envelope
#   returned by ``/graph/relationships/{rut}``.
# * ``DeQuienesPropertyPage`` / ``DeQuienesVehiclePage`` /
#   ``DeQuienesCompanyLocationPage`` — ``{totalCount, <rows>}`` envelopes
#   returned by ``/{properties|vehicles|company-locations}/by-*``.
# * ``DeQuienesRelationship`` — retained as a **deprecated alias** of
#   ``DeQuienesEdge`` so older imports keep compiling.
# ---------------------------------------------------------------------------


class DeQuienesEntityFields(_DeQuienesModelPermissive):
    """Inner ``fields.*`` blob from ``GET /entity/{rut}``.

    Only three keys are pinned (``name``, ``rut``, ``sddocname``); every
    other field (SII history, invoice timeline, regulated positions,
    32-dim embedding) rides through via ``extra="allow"`` so the LLM
    sees the full payload on ``model_dump()``.
    """

    name: str | None = None
    rut: str | None = None
    in_graph: bool | None = None
    # "company" | "person" — the discriminator we actually branch on.
    sddocname: str | None = None


class DeQuienesEntity(_DeQuienesModelPermissive):
    """Top-level envelope from ``GET /entity/{rut}``.

    Two shapes are accepted:

    1. **Live**: ``{"id": "...", "fields": {...}, "pathId": "..."}``.
       This is what the real API returns.
    2. **Legacy flat**: ``{"rut": "...", "name": "...", ...}``.
       Older fixtures + the bare ``DeQuienesEntity(rut=...)`` constructor
       use this shape. A ``@model_validator(mode="before")`` rewrites
       flat inputs into the nested ``fields`` shape so both work.

    ``.rut`` / ``.name`` / ``.entity_kind`` are convenience properties
    that read from ``.fields.*``; they preserve pre-PR call sites like
    ``entity.rut``, ``entity.name``.

    ``found`` is the 404-sentinel channel — ``DeQuienesClient.entity``
    returns ``DeQuienesEntity(rut=..., found=False)`` on a 404 so callers
    can branch without try/except.
    """

    id: str | None = None
    fields: DeQuienesEntityFields | None = None
    path_id: str | None = Field(alias="pathId", default=None)
    # 404 sentinel — set by `DeQuienesClient.entity` when upstream returns 404.
    found: bool = True

    @model_validator(mode="before")
    @classmethod
    def _promote_flat_shape(cls, data: Any) -> Any:
        """Rewrite legacy flat shape ``{rut, name, ...}`` into nested.

        Heuristic: if the input is a dict that carries ``rut`` / ``name`` /
        ``entity_type`` / ``status`` / ``registered_at`` at the top level
        AND lacks a ``fields`` dict, fold those keys into a synthetic
        ``fields`` sub-dict. Downstream ``DeQuienesEntityFields`` swallows
        the rest via ``extra="allow"``.

        Idempotent — already-nested inputs pass through untouched.
        """
        if not isinstance(data, dict):
            return data
        # Already nested — nothing to do.
        if isinstance(data.get("fields"), dict):
            return data
        # Flat shape detector: top-level has `rut` or `name` but no `fields`.
        flat_hints = {"rut", "name", "entity_type", "status", "registered_at", "type"}
        if not any(k in data for k in flat_hints):
            return data

        # Split top-level keys: envelope-keepers vs fields-bound.
        envelope_keys = {"id", "fields", "pathId", "path_id", "found"}
        promoted: dict[str, Any] = {}
        kept: dict[str, Any] = {}
        for k, v in data.items():
            if k in envelope_keys:
                kept[k] = v
            else:
                promoted[k] = v
        if promoted:
            kept["fields"] = promoted
        return kept

    # --- Convenience accessors (read-only) ---------------------------------
    #
    # `@computed_field` exposes these in both attribute access *and*
    # `model_dump()`, so pre-PR callsites like `entity.rut` **and**
    # `dumped["rut"]` keep working unchanged. The underlying truth lives
    # in `self.fields.*`; these are thin proxies.

    @computed_field  # type: ignore[prop-decorator]
    @property
    def rut(self) -> str | None:
        """Top-level ``.rut`` — proxies to ``.fields.rut`` for live shapes."""
        return self.fields.rut if self.fields is not None else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def name(self) -> str | None:
        """Top-level ``.name`` — proxies to ``.fields.name``."""
        return self.fields.name if self.fields is not None else None

    @property
    def entity_kind(self) -> str | None:
        """``"company"`` | ``"person"`` — the ``sddocname`` discriminator.

        Not a ``@computed_field`` — older dumps never carried this key, and
        adding it would ripple through prompt-cache serialisations.
        Callers that need it read ``entity.fields.sddocname`` directly.
        """
        return self.fields.sddocname if self.fields is not None else None

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """Flatten ``fields.*`` back to top-level and drop ``found`` when True.

        Two jobs, both cache-key-parity driven (MEDIUM-2):

        1. **Flatten fields.** The live API returns ``{id, fields: {...},
           pathId}`` but pre-PR dumps were flat (``{rut, name, status,
           ...}``). To keep prompt-cache hit rates stable and not surprise
           LLM consumers, we merge the sub-dict into the top level and
           drop the ``fields`` wrapper. ``id`` and ``path_id``
           (``pathId``) stay at the top so the live payload stays
           legible.
        2. **Drop found=True.** Adding the sentinel field as ``True`` by
           default would shift every cached LLM prompt byte-for-byte,
           wiping cache hit rates. On a 404 (``found=False``) the key
           stays so callers can branch.
        """
        data: dict[str, Any] = super().model_dump(**kwargs)
        # Flatten `fields.*` → top level so dumps look like the pre-PR flat
        # shape *and* carry the live-API rich columns.
        fields_blob = data.pop("fields", None)
        if isinstance(fields_blob, dict):
            for k, v in fields_blob.items():
                # Don't clobber explicit top-level keys (e.g. computed
                # `rut`/`name` already resolved from `fields`).
                data.setdefault(k, v)
        if data.get("found") is True:
            data.pop("found", None)
        return data


class DeQuienesEdge(_DeQuienesModelPermissive):
    """Single edge row from the live ``/graph/relationships/{rut}`` payload.

    Live shape: ``{source, target, label, information_source: {...}}``.

    ``information_source`` is polymorphic — the nested blob has distinct
    schemas per source (``SII_REP``, ``SII_REC_COM``, ``CMF``, ``DOH``,
    ``DO``, ``RES``). We keep it as ``dict[str, Any]`` so every variant
    round-trips through ``model_dump()`` without schema bleed.

    Legacy-name aliases via ``source_rut``/``target_rut``/``relationship``
    properties (and a ``@model_validator`` that accepts either shape on
    input) keep pre-PR callers working unchanged.
    """

    source: str
    target: str
    label: str
    information_source: dict[str, Any] = Field(default_factory=dict)
    # Optional per-edge distance — legacy bare-list fixtures supplied this.
    # Live edges don't carry it (distance is a graph-wide query param).
    distance: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_flat_shape(cls, data: Any) -> Any:
        """Accept ``{source_rut, target_rut, relationship}`` as live shape.

        Older tests and the pre-PR in-connector transformation produced
        the flat Python-side attribute names. Map them to
        ``source``/``target``/``label`` so both shapes validate.
        """
        if not isinstance(data, dict):
            return data
        out = dict(data)
        if "source" not in out and "source_rut" in out:
            out["source"] = out.pop("source_rut")
        if "target" not in out and "target_rut" in out:
            out["target"] = out.pop("target_rut")
        if "label" not in out and "relationship" in out:
            out["label"] = out.pop("relationship")
        # Legacy `from`/`to`/`type` (Rust-fixture shape) — map too.
        if "source" not in out and "from" in out:
            out["source"] = out.pop("from")
        if "target" not in out and "to" in out:
            out["target"] = out.pop("to")
        if "label" not in out and "type" in out:
            out["label"] = out.pop("type")
        return out

    @property
    def source_rut(self) -> str:
        """Legacy-name alias for ``.source``."""
        return self.source

    @property
    def target_rut(self) -> str:
        """Legacy-name alias for ``.target``."""
        return self.target

    @property
    def relationship(self) -> str:
        """Legacy-name alias for ``.label``."""
        return self.label


# Backward-compatibility alias — ``DeQuienesRelationship`` is the old
# name kept for older imports (``from audit_agents.connectors.types
# import DeQuienesRelationship``). New code should use ``DeQuienesEdge``.
DeQuienesRelationship = DeQuienesEdge


class DeQuienesGraph(_DeQuienesModelPermissive):
    """Envelope returned by ``GET /graph/relationships/{rut}``.

    Live shape: ``{"pathCount": N, "relationships": [...], "entityNames":
    {rut: name}}``.

    Behaves list-like over its edges (``len()`` / iteration /
    index-access) so pre-PR callers that treated the client's return
    value as ``list[DeQuienesRelationship]`` keep working.
    """

    path_count: int = Field(alias="pathCount", default=0)
    relationships: list[DeQuienesEdge] = Field(default_factory=list)
    entity_names: dict[str, str] = Field(alias="entityNames", default_factory=dict)

    # List-like proxies so legacy `len(rows)` / `rows[0]` / `for r in rows`
    # callers keep working without a breaking rename.
    def __len__(self) -> int:
        return len(self.relationships)

    def __iter__(self) -> Any:
        return iter(self.relationships)

    def __getitem__(self, index: int) -> DeQuienesEdge:
        return self.relationships[index]

    def __eq__(self, other: object) -> bool:
        """Compare equal to a list of edges (backward-compat for legacy
        tests that did ``assert rows == []`` when rows was a plain list).

        Keeps the standard Pydantic model-equality path when comparing
        two ``DeQuienesGraph`` instances.
        """
        if isinstance(other, list):
            return list(self.relationships) == other
        return super().__eq__(other)

    def __hash__(self) -> int:
        # Frozen model gets a default hash; override here to keep the
        # contract that `__eq__`/``__hash__`` stay consistent even after
        # we broadened equality.
        return hash((self.path_count, tuple(self.relationships)))


class DeQuienesPath(_DeQuienesModel):
    from_rut: str
    to_rut: str
    hops: int
    nodes: list[str]


class DeQuienesLegalEvent(_DeQuienesModelPermissive):
    """Legal event row — live API ``/legal-events/{rut}`` envelope entry.

    Fields are permissive (``extra="allow"``) because the populated
    shape wasn't observable in our drain (SACYR + Calcagni both returned
    empty lists). ``event_id``/``rut`` are best-effort pins.
    """

    event_id: str | None = None
    rut: str | None = None
    kind: str | None = None
    date: str | None = None
    description: str | None = None


class DeQuienesAsset(_DeQuienesModelPermissive):
    """Asset row — properties / vehicles / company-locations.

    Permissive to absorb the live-API column set (``commune_name``,
    ``total_valuation``, ``property_destination``, etc.) without
    pinning every column. Older callers that constructed
    ``DeQuienesAsset(owner_rut=..., kind=..., identifier=...)`` still
    validate — those fields remain declared but optional.
    """

    # Legacy declared columns (older fixtures / constructors).
    owner_rut: str | None = None
    kind: str | None = None
    identifier: str | None = None
    description: str | None = None
    # Live API columns (common across properties/vehicles/locations).
    rut: int | str | None = None
    owner_name: str | None = None
    commune_name: str | None = None
    address: str | None = None


# Alias — the live properties endpoint ships richer rows. Keep
# ``DeQuienesProperty`` as a distinct name but pointing to the same
# permissive shape to avoid duplicate model classes.
DeQuienesProperty = DeQuienesAsset


class _DeQuienesAssetPage(_DeQuienesModelPermissive):
    """Shared base for the three asset-envelope page models.

    Live API shape: ``{"totalCount": N, "<rows_key>": [...]}``. The
    ``<rows_key>`` varies per endpoint (``properties`` / ``vehicles`` /
    ``locations``), so we don't declare the list field here — subclasses
    pin the exact key.
    """

    total_count: int = Field(alias="totalCount", default=0)


class DeQuienesPropertyPage(_DeQuienesAssetPage):
    """``GET /properties/by-owner/{rut}`` envelope.

    Shape: ``{"totalCount": N, "properties": [...]}``.
    """

    properties: list[DeQuienesAsset] = Field(default_factory=list)


class DeQuienesVehiclePage(_DeQuienesAssetPage):
    """``GET /vehicles/by-owner/{rut}`` envelope.

    Shape: ``{"totalCount": N, "vehicles": [...]}``. Key name assumed
    to mirror ``properties`` pending a live-drain probe against a RUT
    with vehicles.
    """

    vehicles: list[DeQuienesAsset] = Field(default_factory=list)


class DeQuienesCompanyLocationPage(_DeQuienesAssetPage):
    """``GET /company-locations/by-rut/{rut}`` envelope.

    Shape: ``{"totalCount": N, "locations": [...]}``. Key name assumed
    to mirror ``properties`` pending a live-drain probe.
    """

    locations: list[DeQuienesAsset] = Field(default_factory=list)


class DeQuienesDiarioHit(_DeQuienesModel):
    publication_id: str
    kind: str
    title: str
    date: str


class DeQuienesDiarioDocument(_DeQuienesModel):
    """Full Diario Oficial document (content + metadata).

    Returned by `DeQuienesClient.diario_document(cve_id)` — the new method
    added by the auditors-reference rewrite. Shape matches the
    `dq_legal.rs::execute_diario_document` fixture.
    """

    cve_id: str
    title: str | None = None
    content: str | None = None


class DeQuienesCandidate(_DeQuienesModel):
    rut: str
    name: str
    score: float | None = None
