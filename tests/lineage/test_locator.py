"""EvidenceRef locator parse + resolve.

Grammar:

    pipeline_state[job=<job_id>, stage=<stage_name>].<dotted.path>[<index>]

Parses to a typed `LocatorParts` object carrying `job_id: int`,
`stage_name: str`, and a flat `path: list[str | int]` of segment tokens.
The resolver queries a preseeded `pipeline_state` row and descends the
JSONB sub-document by each path segment.
"""

from __future__ import annotations

import json

import pytest


def test_parse_locator_simple_path() -> None:
    from audit_agents.lineage import parse_locator

    parts = parse_locator("pipeline_state[job=42, stage=council].opinions[5].reasoning")
    assert parts.job_id == 42
    assert parts.stage_name == "council"
    assert parts.path == ["opinions", 5, "reasoning"]


def test_parse_locator_orders_fixture() -> None:
    from audit_agents.lineage import parse_locator

    parts = parse_locator("pipeline_state[job=42, stage=orders].flagged[3]")
    assert parts.job_id == 42
    assert parts.stage_name == "orders"
    assert parts.path == ["flagged", 3]


def test_parse_locator_no_trailing_path() -> None:
    from audit_agents.lineage import parse_locator

    parts = parse_locator("pipeline_state[job=7, stage=summary]")
    assert parts.job_id == 7
    assert parts.stage_name == "summary"
    assert parts.path == []


def test_parse_locator_rejects_malformed() -> None:
    from audit_agents.lineage import LocatorParseError, parse_locator

    with pytest.raises(LocatorParseError):
        parse_locator("not-a-locator")
    with pytest.raises(LocatorParseError):
        parse_locator("pipeline_state[stage=orders].flagged")  # missing job
    with pytest.raises(LocatorParseError):
        parse_locator("pipeline_state[job=abc, stage=orders]")  # non-integer job


def test_navigate_path_descends_jsonb_like_dict() -> None:
    """Pure-Python navigation without database — tests path descent logic."""
    from audit_agents.lineage import navigate

    doc = {
        "opinions": [
            {"round": 1, "reasoning": "c1"},
            {"round": 2, "reasoning": "m2"},
        ],
        "aggregate_severity": "HIGH",
    }
    assert navigate(doc, ["opinions", 1, "reasoning"]) == "m2"
    assert navigate(doc, ["aggregate_severity"]) == "HIGH"
    assert navigate(doc, []) is doc


# ---------------------------------------------------------------------------
# Resolver round-trip against a preseeded `pipeline_state` row. Uses the
# third-DB container (dipres) since it already has a pytest-postgresql
# factory; migration 003 is applied inline to give us the table.
# ---------------------------------------------------------------------------


async def test_resolve_hits_pipeline_state_row(dipres_db: object) -> None:
    """End-to-end: seed a pipeline_state row, resolve a locator, get the value."""
    import asyncpg

    from audit_agents.lineage import resolve

    # Apply migration 003 inline (we don't need the runner yet).
    output = {
        "opinions": [
            {"round": 1, "personality": "contrarian", "reasoning": "c1"},
            {"round": 1, "personality": "multiperspective", "reasoning": "m1"},
            {"round": 1, "personality": "strategic", "reasoning": "s1"},
            {"round": 2, "personality": "contrarian", "reasoning": "c2"},
            {"round": 2, "personality": "multiperspective", "reasoning": "m2"},
            {"round": 2, "personality": "strategic", "reasoning": "REAL-STRATEGIC-R2"},
        ]
    }

    with dipres_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pipeline_state (
                job_id BIGINT NOT NULL,
                stage_name TEXT NOT NULL,
                output_json JSONB NOT NULL,
                dollars NUMERIC(10,4) NOT NULL DEFAULT 0,
                completed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (job_id, stage_name)
            );
            """
        )
        cur.execute(
            "INSERT INTO pipeline_state (job_id, stage_name, output_json, dollars) "
            "VALUES (%s, %s, %s, %s)",
            (42, "council", json.dumps(output), 0.0),
        )
    dipres_db.commit()  # type: ignore[attr-defined]

    # Connect via asyncpg against the same DB the pytest fixture created.
    info = dipres_db.info  # type: ignore[attr-defined]
    dsn = f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"
    conn = await asyncpg.connect(dsn=dsn)
    try:
        value = await resolve("pipeline_state[job=42, stage=council].opinions[5].reasoning", conn)
        assert value == "REAL-STRATEGIC-R2"
    finally:
        await conn.close()


async def test_resolve_round_trip_evidence_ref(dipres_db: object) -> None:
    """Build an EvidenceRef from a real stage output, re-resolve, get same data."""
    import asyncpg

    from audit_agents.lineage import resolve
    from audit_agents.schemas import EvidenceRef

    output = {
        "flagged": [
            {"order_id": "OC-1", "flag_codes": ["VAGUE"]},
            {"order_id": "OC-2", "flag_codes": ["ALCOHOL"]},
        ]
    }

    with dipres_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pipeline_state (
                job_id BIGINT NOT NULL,
                stage_name TEXT NOT NULL,
                output_json JSONB NOT NULL,
                dollars NUMERIC(10,4) NOT NULL DEFAULT 0,
                completed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (job_id, stage_name)
            );
            """
        )
        cur.execute(
            "INSERT INTO pipeline_state (job_id, stage_name, output_json, dollars) "
            "VALUES (%s, %s, %s, %s)",
            (7, "orders", json.dumps(output), 0.0),
        )
    dipres_db.commit()  # type: ignore[attr-defined]

    ref = EvidenceRef(
        kind="order",
        stage="orders",
        locator="pipeline_state[job=7, stage=orders].flagged[1]",
    )

    info = dipres_db.info  # type: ignore[attr-defined]
    dsn = f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"
    conn = await asyncpg.connect(dsn=dsn)
    try:
        value = await resolve(ref.locator, conn)
        assert value == {"order_id": "OC-2", "flag_codes": ["ALCOHOL"]}
    finally:
        await conn.close()
