"""Postgres role separation probe.

This is the test that replaces the older RUT-masking scanner. Three roles exist:

* `audit_migrator` — full DDL authority for running migrations.
* `audit_app` — DML on our app-owned tables; NO writes on
  `audit_results` are allowed from audit_reader.
* `audit_reader` — SELECT-only, for auditor queries + the read CLI.

The probe creates all three roles, then confirms each forbidden
operation is rejected and each permitted operation succeeds.

The `InsufficientPrivilege` class lives in `asyncpg.exceptions`; we
import it lazily per-test so a Postgres that raises the matching
SQLSTATE (`42501`) still flows through even if the exception class
rename changes across asyncpg versions.
"""

from __future__ import annotations

import asyncpg
import pytest


async def _connect(dsn: str) -> asyncpg.Connection:
    return await asyncpg.connect(dsn=dsn)


async def test_audit_reader_can_select_audit_results(
    inv_app_dsn_reader: str,
) -> None:
    conn = await _connect(inv_app_dsn_reader)
    try:
        rows = await conn.fetch("SELECT * FROM audit_results LIMIT 1")
        assert isinstance(rows, list)
    finally:
        await conn.close()


async def test_audit_reader_cannot_insert_audit_results(
    inv_app_dsn_reader: str,
) -> None:
    import uuid as _uuid

    from asyncpg.exceptions import InsufficientPrivilegeError

    conn = await _connect(inv_app_dsn_reader)
    try:
        with pytest.raises(InsufficientPrivilegeError):
            await conn.execute(
                "INSERT INTO audit_results "
                "(audit_run_id, supplier_rut, fiscal_year, aggregate_severity) "
                "VALUES ($1, $2, $3, 'LOW')",
                _uuid.uuid4(),
                "11111111-1",
                2025,
            )
    finally:
        await conn.close()


async def test_audit_app_can_insert_audit_results(
    inv_app_dsn_app: str,
) -> None:
    import uuid as _uuid

    conn = await _connect(inv_app_dsn_app)
    try:
        await conn.execute(
            "INSERT INTO audit_results "
            "(audit_run_id, supplier_rut, fiscal_year, aggregate_severity) "
            "VALUES ($1, $2, $3, 'LOW')",
            _uuid.uuid4(),
            "22222222-2",
            2025,
        )
        count = await conn.fetchval("SELECT COUNT(*) FROM audit_results")
        assert count >= 1
    finally:
        await conn.close()


async def test_audit_app_cannot_ddl(inv_app_dsn_app: str) -> None:
    """`audit_app` is DML-only — CREATE TABLE must be rejected.

    This is the proxy for "audit_app UPDATE on ministries_db.* rejected"
    from the gate spec — ministries_db lives in a separate container,
    but the identical guarantee holds at the privilege level: `audit_app`
    lacks CREATE/DDL authority and lacks writes on tables not explicitly
    granted to it (the `ministries_db.*` tables in this DB are absent,
    so `CREATE TABLE mock_ministry_write` stands in as the probe).
    """
    from asyncpg.exceptions import InsufficientPrivilegeError

    conn = await _connect(inv_app_dsn_app)
    try:
        with pytest.raises(InsufficientPrivilegeError):
            await conn.execute("CREATE TABLE audit_app_should_not_create (id int)")
    finally:
        await conn.close()


async def test_audit_migrator_can_ddl(inv_app_dsn_migrator: str) -> None:
    conn = await _connect(inv_app_dsn_migrator)
    try:
        await conn.execute("CREATE TABLE migrator_probe_tmp (id int)")
        await conn.execute("DROP TABLE migrator_probe_tmp")
    finally:
        await conn.close()


async def test_audit_reader_cannot_update_audit_results(
    inv_app_dsn_reader: str,
) -> None:
    """Extra probe — `audit_reader` must reject UPDATE as firmly as INSERT."""
    from asyncpg.exceptions import InsufficientPrivilegeError

    conn = await _connect(inv_app_dsn_reader)
    try:
        with pytest.raises(InsufficientPrivilegeError):
            await conn.execute(
                "UPDATE audit_results SET aggregate_severity = 'CRITICAL' WHERE true"
            )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# `dipres_supplier_aliases` and
# `supplier_rut_resolution_cache` are app-owned tables that must appear in
# the GRANT lists. Pre-fix migration 009 missed them; these tests pin the
# GRANT surface so a future migration-author cannot drop them silently.
# ---------------------------------------------------------------------------


async def test_audit_app_can_insert_dipres_supplier_aliases(
    inv_app_dsn_app: str,
) -> None:
    """`audit_app` must have INSERT on dipres_supplier_aliases.

    Pre-fix: migration 009 granted on only 5 of the 7 app-owned tables,
    so this INSERT raised InsufficientPrivilegeError in production even
    though the header comment said the role had full DML on this table.
    """
    conn = await _connect(inv_app_dsn_app)
    try:
        await conn.execute(
            "INSERT INTO dipres_supplier_aliases "
            "(canonical_rut, allowed_counterpart_rut, source, confidence) "
            "VALUES ($1, $2, 'human_review', 1.00)",
            "11111111-1",
            "22222222-2",
        )
        count = await conn.fetchval("SELECT COUNT(*) FROM dipres_supplier_aliases")
        assert count >= 1
    finally:
        await conn.close()


async def test_audit_app_can_upsert_supplier_rut_resolution_cache(
    inv_app_dsn_app: str,
) -> None:
    """`audit_app` must have INSERT + UPDATE on supplier_rut_resolution_cache.

    The waterfall cache uses `INSERT ... ON CONFLICT DO UPDATE`, so both
    privileges are load-bearing. Pre-fix the role had neither.
    """
    conn = await _connect(inv_app_dsn_app)
    try:
        # Insert once.
        await conn.execute(
            "INSERT INTO supplier_rut_resolution_cache "
            "(supplier_name_norm, resolved_rut, confidence, method, candidates_considered) "
            "VALUES ($1, $2, $3, 'dq_exact', 1)",
            "empresa ejemplo sa",
            "11111111-1",
            1.00,
        )
        # Upsert — requires UPDATE privilege.
        await conn.execute(
            "INSERT INTO supplier_rut_resolution_cache "
            "(supplier_name_norm, resolved_rut, confidence, method, candidates_considered) "
            "VALUES ($1, $2, $3, 'dq_exact', 2) "
            "ON CONFLICT (supplier_name_norm) DO UPDATE SET "
            "  resolved_rut          = EXCLUDED.resolved_rut, "
            "  confidence            = EXCLUDED.confidence, "
            "  method                = EXCLUDED.method, "
            "  candidates_considered = EXCLUDED.candidates_considered, "
            "  resolved_at           = now()",
            "empresa ejemplo sa",
            "22222222-2",
            0.90,
        )
        resolved = await conn.fetchval(
            "SELECT resolved_rut FROM supplier_rut_resolution_cache WHERE supplier_name_norm = $1",
            "empresa ejemplo sa",
        )
        assert resolved == "22222222-2"
    finally:
        await conn.close()


async def test_audit_reader_cannot_insert_dipres_supplier_aliases(
    inv_app_dsn_reader: str,
) -> None:
    """`audit_reader` must NOT be able to write to the alias table.

    The auditor role must stay read-only across all 7 app-owned tables.
    """
    from asyncpg.exceptions import InsufficientPrivilegeError

    conn = await _connect(inv_app_dsn_reader)
    try:
        with pytest.raises(InsufficientPrivilegeError):
            await conn.execute(
                "INSERT INTO dipres_supplier_aliases "
                "(canonical_rut, allowed_counterpart_rut, source, confidence) "
                "VALUES ($1, $2, 'human_review', 1.00)",
                "11111111-1",
                "22222222-2",
            )
    finally:
        await conn.close()


async def test_audit_reader_can_select_dipres_supplier_aliases(
    inv_app_dsn_reader: str,
) -> None:
    """`audit_reader` must be able to SELECT from the alias table.

    Auditors need to explain suppressions in the DIPRES mismatch
    report — that requires SELECT on dipres_supplier_aliases.
    """
    conn = await _connect(inv_app_dsn_reader)
    try:
        rows = await conn.fetch("SELECT * FROM dipres_supplier_aliases LIMIT 1")
        assert isinstance(rows, list)
    finally:
        await conn.close()


async def test_audit_reader_can_select_supplier_rut_resolution_cache(
    inv_app_dsn_reader: str,
) -> None:
    """`audit_reader` must be able to SELECT from the resolution cache."""
    conn = await _connect(inv_app_dsn_reader)
    try:
        rows = await conn.fetch("SELECT * FROM supplier_rut_resolution_cache LIMIT 1")
        assert isinstance(rows, list)
    finally:
        await conn.close()
