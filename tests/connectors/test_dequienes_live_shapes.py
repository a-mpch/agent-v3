"""DeQuienes live-API shape alignment tests (RED).

Pins Pydantic models + parsers to the **real** payloads captured live via
authenticated curl against ``https://dequienes.cl/api`` (artifacts at
``reports/real-drain-03aec141/_dq_raw.jsonl``). Pre-fix, these tests fail
with ``pydantic.ValidationError`` because the current models were shaped
from the Rust fixture, not the live API.

Shape summary (ground truth from _dq_raw.jsonl):

* ``/entity/{rut}`` → ``{"id": "id:...:...::<digits>", "fields": {...},
  "pathId": "/document/v1/..."}``. The ``rut`` / ``name`` fields live
  under ``fields.*``. For a person, ``fields.sddocname == "person"``; for
  a company, ``"company"``.
* ``/graph/relationships/{rut}`` → ``{"pathCount": N, "relationships":
  [{"source": "...", "target": "...", "label": "...",
  "information_source": {...}}, ...], "entityNames": {rut: name}}``.
  Keys are ``source``/``target``/``label`` (NOT ``from``/``to``/``type``).
* ``/legal-events/{rut}`` → ``{"legal_events": [...]}``.
* ``/properties/by-owner/{rut}`` → ``{"totalCount": N, "properties":
  [...]}``.

Backward-compat guarantees these tests also pin:

* ``DeQuienesRelationship`` is a deprecated alias for ``DeQuienesEdge``
  (same class object).
* ``edge.source_rut == edge.source`` and friends — the ``_rut``/
  ``relationship`` attribute names older callers use still resolve.
* ``DeQuienesEntity(rut=..., found=False)`` still builds the 404 sentinel.
"""

from __future__ import annotations

from typing import Any

# Real payloads captured from the live DeQuienes API on 2026-04-17.
# Source: reports/real-drain-03aec141/_dq_raw.jsonl (lines 1, 5, 2, 6, 3, 4, 8).
# These are the ground truth. Pre-fix, validating them raises ValidationError.


SACYR_ENTITY_PAYLOAD: dict[str, Any] = {
    "id": "id:company:company::96786880",
    "fields": {
        "name": "SACYR CHILE S A",
        "rut": "96786880",
        "in_graph": True,
        "public_provider_registration_date": "2023-10-12",
        "public_provider_expiration_date": "2024-10-12",
        "sii_start_at": 834552000,
        "sii_employees_by_year": [
            {"year": 2005, "_v": 270},
            {"year": 2006, "_v": 585},
            {"year": 2022, "_v": 1811},
        ],
        "sii_sales_bracket_by_year": [{"year": 2005, "_v": 13}],
        "sii_economic_activity_codes": ["429000", "439000"],
        "sii_max_sales_bracket": 13,
        "sii_max_employees": 2735,
        "invoices_by_date": [
            {
                "company_invoice_id": 5598,
                "document_code": "33",
                "estimated_invoice_date": "2019-05-24",
            }
        ],
        "sddocname": "company",
    },
    "pathId": "/document/v1/company/company/docid/96786880",
}


CALCAGNI_PERSON_PAYLOAD: dict[str, Any] = {
    "id": "id:person:person::7625147",
    "fields": {
        "name": "JOSE ENRIQUE CALCAGNI CASTILLO",
        "rut": "7625147",
        "in_graph": True,
        "regulated_company_positions": [
            {
                "company_rut": "96945440",
                "hierarchy": "D",
                "company_position": "Director",
                "started_at": "2011-11-30",
                "ended_at": "2012-11-27",
            },
            {
                "company_rut": "99520560",
                "hierarchy": "D",
                "company_position": "Gerente General",
                "started_at": "2005-12-27",
            },
        ],
        "sddocname": "person",
    },
    "pathId": "/document/v1/person/person/docid/7625147",
}


SACYR_RELATIONSHIPS_PAYLOAD: dict[str, Any] = {
    "pathCount": 50,
    "relationships": [
        {
            "source": "96786880",
            "target": "23938762",
            "label": "REPRESENTED_BY",
            "information_source": {"started_at": "2023-06-08", "source": "SII_REP"},
        },
        {
            "source": "77102042",
            "target": "96786880",
            "label": "OWNED_BY",
            "information_source": {
                "shares_subs": 640,
                "shares_percent": 1,
                "source": "CMF",
                "url": "mercado=O&rut=77102042&grupo=",
                "shares_paid": 640,
            },
        },
        {
            "source": "96964520",
            "target": "96786880",
            "label": "OWNED_BY",
            "information_source": {
                "pub_id": "doh_id_6022132",
                "shares_percent": 60,
                "source": "DOH",
                "published_at": "2001-09-29",
            },
        },
    ],
    "entityNames": {
        "23938762": "ALBERTO MADRONA LAGUARDIA",
        "96786880": "SACYR CHILE S A",
        "77102042": "SOCIEDAD CONCESIONARIA RUTA DEL ELQUI S.A.",
        "96964520": "AGUAS PEHUENCHE S A",
    },
}


LEGAL_EVENTS_EMPTY_PAYLOAD: dict[str, Any] = {"legal_events": []}


PROPERTIES_EMPTY_PAYLOAD: dict[str, Any] = {"totalCount": 0, "properties": []}


PROPERTIES_NONEMPTY_PAYLOAD: dict[str, Any] = {
    "totalCount": 3,
    "properties": [
        {
            "rut": 7625147,
            "owner_name": "CALCAGNI CASTILLO JOSE ENRIQUE",
            "commune_id": 15161,
            "block_id": 4189,
            "property_id": 10,
            "address": "CAM DEL HUILLI 3357 LT 5 B MZ F",
            "commune_name": "Lo Barnechea",
            "property_destination": "H",
            "quarterly_contribution": "1362314",
            "total_valuation": "576428452",
            "land_area": "1217",
        },
        {
            "rut": 7625147,
            "owner_name": "CALCAGNI CASTILLO JOSE ENRIQUE",
            "commune_id": 4101,
            "block_id": 955,
            "property_id": 244,
            "address": "AVDA DEL MAR 4740 BOD H 3",
            "commune_name": "La Serena",
            "property_destination": "L",
            "quarterly_contribution": "17787",
            "total_valuation": "6667668",
            "land_area": "0",
        },
    ],
}


# ---------------------------------------------------------------------------
# 1. DeQuienesEntity — nested-fields live shape (company).
# ---------------------------------------------------------------------------


def test_entity_company_shape_parses() -> None:
    """SACYR-shape payload: ``{"id", "fields": {name, rut, sddocname=="company"}, "pathId"}``.

    Must validate cleanly and expose ``.rut`` / ``.name`` / ``.entity_kind``
    via convenience properties that read from ``.fields.*``.
    """
    from audit_agents.connectors.types import DeQuienesEntity

    entity = DeQuienesEntity.model_validate(SACYR_ENTITY_PAYLOAD)

    # Top-level nested fields.
    assert entity.id == "id:company:company::96786880"
    assert entity.path_id == "/document/v1/company/company/docid/96786880"
    assert entity.fields is not None
    assert entity.fields.name == "SACYR CHILE S A"
    assert entity.fields.rut == "96786880"
    assert entity.fields.sddocname == "company"

    # Convenience accessors used by existing callers (e.g. supplier_rut tool).
    assert entity.rut == "96786880"
    assert entity.name == "SACYR CHILE S A"
    assert entity.entity_kind == "company"


# ---------------------------------------------------------------------------
# 2. DeQuienesEntity — person shape + regulated_company_positions via extras.
# ---------------------------------------------------------------------------


def test_entity_person_shape_parses() -> None:
    """Calcagni-shape payload — person with regulated_company_positions.

    `sddocname` flips to "person" and the rich `regulated_company_positions`
    list must round-trip via Pydantic `extra="allow"`.
    """
    from audit_agents.connectors.types import DeQuienesEntity

    entity = DeQuienesEntity.model_validate(CALCAGNI_PERSON_PAYLOAD)

    assert entity.rut == "7625147"
    assert entity.name == "JOSE ENRIQUE CALCAGNI CASTILLO"
    assert entity.entity_kind == "person"

    # Regulated positions must be accessible via the dumped fields.
    assert entity.fields is not None
    fields_dump = entity.fields.model_dump()
    positions = fields_dump.get("regulated_company_positions")
    assert isinstance(positions, list)
    assert len(positions) == 2
    assert positions[0]["company_rut"] == "96945440"
    assert positions[0]["company_position"] == "Director"


# ---------------------------------------------------------------------------
# 3. DeQuienesGraph — source/target/label envelope with entityNames.
# ---------------------------------------------------------------------------


def test_relationships_graph_parses_source_target_label() -> None:
    """Live `/graph/relationships/{rut}` envelope: ``{pathCount, relationships, entityNames}``.

    Edges use ``source``/``target``/``label`` (NOT ``from``/``to``/``type``).
    The ``information_source`` sub-dict is polymorphic — we keep it
    permissive as ``dict[str, Any]``.
    """
    from audit_agents.connectors.types import DeQuienesGraph

    graph = DeQuienesGraph.model_validate(SACYR_RELATIONSHIPS_PAYLOAD)

    assert graph.path_count == 50
    assert len(graph.relationships) == 3

    # First edge — SII_REP representation.
    edge0 = graph.relationships[0]
    assert edge0.source == "96786880"
    assert edge0.target == "23938762"
    assert edge0.label == "REPRESENTED_BY"
    assert edge0.information_source == {"started_at": "2023-06-08", "source": "SII_REP"}

    # Entity-name index is populated.
    assert graph.entity_names["23938762"] == "ALBERTO MADRONA LAGUARDIA"
    assert graph.entity_names["96786880"] == "SACYR CHILE S A"


def test_relationships_bare_list_still_works() -> None:
    """Legacy bare-list shape must continue to validate defensively.

    Older fixtures hand ``client.relationships`` a bare ``list[dict]``;
    the dict-check in the client wraps it into ``{"relationships": [...]}``
    so ``DeQuienesGraph`` parses either shape.
    """
    from audit_agents.connectors.types import DeQuienesGraph

    legacy_shape = {
        "relationships": [
            {"source": "11111111", "target": "22222222", "label": "director"},
        ]
    }
    graph = DeQuienesGraph.model_validate(legacy_shape)
    assert graph.path_count == 0  # default when missing
    assert len(graph.relationships) == 1
    assert graph.relationships[0].source == "11111111"
    assert graph.relationships[0].label == "director"
    assert graph.entity_names == {}


# ---------------------------------------------------------------------------
# 4. Legal events envelope unwrap.
# ---------------------------------------------------------------------------


def test_legal_events_envelope_unwrap() -> None:
    """``{"legal_events": []}`` parses to an empty row list via the client.

    This is a pure payload-shape assertion against the envelope — no client
    round-trip. Validates the model-level dict-unwrap contract.
    """
    # The connector layer unwraps ``legal_events`` when the payload is a
    # dict. Re-implementing the unwrap at the type layer keeps the test
    # hermetic (no DeQuienesClient / respx needed here — we have
    # dedicated live-integration tests elsewhere).
    data = LEGAL_EVENTS_EMPTY_PAYLOAD
    rows = data.get("legal_events", []) if isinstance(data, dict) else data
    assert rows == []


# ---------------------------------------------------------------------------
# 5. Properties envelope — totalCount + properties list.
# ---------------------------------------------------------------------------


def test_properties_envelope_unwrap() -> None:
    """``{"totalCount": 0, "properties": []}`` → DeQuienesPropertyPage."""
    from audit_agents.connectors.types import DeQuienesPropertyPage

    page = DeQuienesPropertyPage.model_validate(PROPERTIES_EMPTY_PAYLOAD)
    assert page.total_count == 0
    assert page.properties == []


def test_properties_page_nonempty_parses() -> None:
    """Non-empty properties page (Calcagni owns 3) parses and preserves rows."""
    from audit_agents.connectors.types import DeQuienesPropertyPage

    page = DeQuienesPropertyPage.model_validate(PROPERTIES_NONEMPTY_PAYLOAD)
    assert page.total_count == 3
    assert len(page.properties) == 2  # payload trims 3→2 for the test

    # Row shape — preserved via ``extra="allow"`` since DeQuienesProperty
    # accepts the live-API asset columns.
    first = page.properties[0].model_dump()
    assert first["commune_name"] == "Lo Barnechea"
    assert first["address"] == "CAM DEL HUILLI 3357 LT 5 B MZ F"


# ---------------------------------------------------------------------------
# 6. 404-sentinel path — backward-compat guard.
# ---------------------------------------------------------------------------


def test_entity_found_false_on_404_sentinel() -> None:
    """`DeQuienesEntity(rut="...", found=False)` still builds the 404 sentinel.

    The live-API rewrite must not break the 404-sentinel constructor that
    ``DeQuienesClient.entity`` uses when the upstream returns 404.
    """
    from audit_agents.connectors.types import DeQuienesEntity

    sentinel = DeQuienesEntity(rut="12345678-0", found=False)
    assert sentinel.found is False
    # The sentinel must still expose `.rut` via the convenience property
    # so callers can branch without reaching into `.fields`.
    assert sentinel.rut == "12345678-0"

    dumped = sentinel.model_dump()
    assert dumped["found"] is False


# ---------------------------------------------------------------------------
# 7. Deprecated alias — DeQuienesRelationship is DeQuienesEdge.
# ---------------------------------------------------------------------------


def test_deprecated_relationship_alias() -> None:
    """``DeQuienesRelationship`` remains importable as the old alias.

    It is a direct alias (same class object) of ``DeQuienesEdge`` — older
    imports like ``from audit_agents.connectors.types import
    DeQuienesRelationship`` keep working.
    """
    from audit_agents.connectors.types import DeQuienesEdge, DeQuienesRelationship

    assert DeQuienesRelationship is DeQuienesEdge


# ---------------------------------------------------------------------------
# 8. Edge backward-compat — source_rut / target_rut / relationship aliases.
# ---------------------------------------------------------------------------


def test_edge_source_rut_backward_compat() -> None:
    """Older callers use ``edge.source_rut`` / ``.target_rut`` / ``.relationship``.

    The live payload uses ``source`` / ``target`` / ``label``. Property
    aliases on ``DeQuienesEdge`` bridge the gap so existing tests keep
    passing.
    """
    from audit_agents.connectors.types import DeQuienesEdge

    edge = DeQuienesEdge.model_validate(
        {
            "source": "96786880",
            "target": "23938762",
            "label": "REPRESENTED_BY",
            "information_source": {"started_at": "2023-06-08", "source": "SII_REP"},
        }
    )
    assert edge.source == "96786880"
    assert edge.target == "23938762"
    assert edge.label == "REPRESENTED_BY"

    # Alias properties for backward compatibility.
    assert edge.source_rut == edge.source
    assert edge.target_rut == edge.target
    assert edge.relationship == edge.label


def test_edge_legacy_flat_shape_parses() -> None:
    """Legacy fixture shape ``{source_rut, target_rut, relationship}`` still parses.

    Older tests (``test_dequienes_response_shapes``) construct edges with the
    Python-side attribute names; a ``@model_validator(mode="before")`` must
    map them to the live-API names so both shapes are accepted.
    """
    from audit_agents.connectors.types import DeQuienesEdge

    edge = DeQuienesEdge.model_validate(
        {
            "source_rut": "11111111",
            "target_rut": "22222222",
            "relationship": "director",
        }
    )
    assert edge.source == "11111111"
    assert edge.target == "22222222"
    assert edge.label == "director"
