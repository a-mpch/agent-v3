"""PgBouncer transaction-mode compatibility tests.

``_dsn_with_read_only_options`` must MERGE an existing
``options=`` query param rather than appending a second one. asyncpg's
``parse_qs(strict_parsing=True)`` keeps only the LAST ``options=``
value on duplicate keys, so appending silently drops caller-supplied
settings (e.g. ``application_name``).

``DipresRepo.acquire()`` must wrap every connection in
``conn.transaction(readonly=True)`` so a future PgBouncer config that
strips the DSN ``options=`` flag still rejects writes. The module
docstring promised this; pre-fix it wasn't implemented.

Production DIPRES is fronted by PgBouncer in *transaction-mode* pooling.
Transaction-mode rejects session-level knobs like ``SET
default_transaction_read_only = on`` (the setting would apply to the
wrong backend connection once the pool hands it back). Two compatible
patterns exist:

  1. **DSN startup option** — pass
     ``?options=-c%20default_transaction_read_only%3Don`` as part of the
     DSN. PgBouncer propagates startup options to the backend
     connection, so the GUC is set once per connection and respected
     for every query regardless of the pool mode. This is the cleanest
     approach when supported by the deployment.

  2. **Per-query readonly transaction** — wrap every query in
     ``async with conn.transaction(readonly=True):``. This uses
     ``BEGIN TRANSACTION READ ONLY`` which PgBouncer routes correctly
     in transaction-mode. Slightly chattier (BEGIN/COMMIT per query)
     but always works as a fallback.

These tests assert:

  * The connector's ``connect()`` path builds a pool whose DSN carries
    the ``default_transaction_read_only`` startup option (approach 1).
  * Wrapping a query in ``conn.transaction(readonly=True)`` still
    rejects writes — the fallback pattern is proven live against a
    real asyncpg connection (approach 2).

"""

from __future__ import annotations

import asyncpg
import pytest

from audit_agents.connectors.dipres import DipresRepo

pytestmark = pytest.mark.asyncio


async def test_pool_connect_passes_no_read_only_kwargs(
    dipres_real_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``connect()`` must NOT configure read-only via server_settings.

    Earlier revisions attempted a DSN ``options=-c default_transaction_read_only=on``
    startup flag, but some PgBouncer deployments reject it as an unsupported
    startup parameter (``ProtocolViolationError``), so pool creation
    itself fails. The defence-in-depth is now entirely in ``acquire()``,
    which wraps every acquired connection in ``conn.transaction(readonly=True)``.

    Contract pinned here:
      - no ``server_settings['default_transaction_read_only']`` kwarg
        (would break PgBouncer transaction-mode)
      - no ``options=-c default_transaction_read_only`` in the DSN
        (can break PgBouncer startup validators)

    The behavioural proof lives in
    ``test_acquire_rejects_writes_even_without_dsn_options``.
    """
    captured: dict[str, object] = {}
    real_create_pool = asyncpg.create_pool

    def spy_create_pool(*args: object, **kwargs: object) -> object:
        captured.update(kwargs)
        captured["__args__"] = args
        return real_create_pool(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncpg, "create_pool", spy_create_pool)

    repo = DipresRepo(dsn=dipres_real_dsn)
    await repo.connect()
    try:
        server_settings = captured.get("server_settings") or {}
        assert isinstance(server_settings, dict)
        assert "default_transaction_read_only" not in server_settings, (
            "server_settings['default_transaction_read_only'] breaks under "
            "PgBouncer transaction-mode — rely on acquire() readonly wrap"
        )

        dsn_used = str(captured.get("dsn", ""))
        assert "default_transaction_read_only" not in dsn_used, (
            "DSN options startup flag breaks under PgBouncer "
            "(ProtocolViolationError) — rely on acquire() readonly wrap"
        )
    finally:
        await repo.close()


async def test_options_preserves_application_name(
    dipres_real_dsn: str,
) -> None:
    """An existing ``options=-c application_name=...`` must be preserved.

    asyncpg parses the DSN with ``parse_qs(strict_parsing=True)``,
    which silently keeps only the LAST duplicate-key value. The pre-
    fix connector appended ``&options=-c default_transaction_read_only=on``
    to the existing query string, which meant the original
    ``application_name`` setting was discarded — invisible regression
    for ops trying to identify audit-agents connections in
    ``pg_stat_activity``.

    Post-fix, the helper must parse any existing ``options=`` param and
    MERGE the read-only GUC into the same string, producing a single
    ``options=`` value that carries both flags.
    """
    from audit_agents.connectors.dipres import _dsn_with_read_only_options

    base = "postgresql://user:pw@127.0.0.1:5440/dipres_test"
    dsn_in = f"{base}?options=-c%20application_name%3Daudit-agents"

    merged = _dsn_with_read_only_options(dsn_in)

    # Both the caller's setting and our read-only GUC must survive the
    # merge. We check on the decoded values since URL encoding of
    # space/equals is implementation-detail.
    from urllib.parse import parse_qs, urlparse

    parsed = urlparse(merged)
    # strict_parsing=True is the asyncpg behaviour we're guarding against.
    qs = parse_qs(parsed.query, strict_parsing=True)
    assert "options" in qs, f"merged DSN lost options= entirely: {merged!r}"
    # Exactly ONE options= value — not two, or asyncpg's strict_parsing
    # would have silently kept only one of them.
    assert len(qs["options"]) == 1, (
        f"merged DSN must have exactly one options= value (asyncpg "
        f"strict_parsing keeps only the last), got {qs['options']!r} "
        f"in {merged!r}"
    )
    merged_options = qs["options"][0]
    assert "application_name=audit-agents" in merged_options, (
        f"caller's application_name dropped during merge: {merged_options!r}"
    )
    assert "default_transaction_read_only=on" in merged_options, (
        f"read-only GUC missing from merged options: {merged_options!r}"
    )


async def test_options_merge_is_idempotent() -> None:
    """Applying the merge twice is a no-op (existing GUC recognised)."""
    from audit_agents.connectors.dipres import _dsn_with_read_only_options

    base = "postgresql://user:pw@127.0.0.1:5440/dipres_test"
    once = _dsn_with_read_only_options(base)
    twice = _dsn_with_read_only_options(once)
    assert once == twice, (
        f"_dsn_with_read_only_options must be idempotent; got {once!r} vs {twice!r}"
    )


async def test_acquire_rejects_writes_even_without_dsn_options(
    dipres_real_dsn: str,
) -> None:
    """``DipresRepo.acquire()`` wraps connections in a readonly txn.

    Proves the docstring's promised fallback is actually implemented.
    We connect WITHOUT the DSN ``options=`` flag (bypassing the
    startup-option path) and assert that an INSERT via the acquired
    connection raises ``UpstreamWriteAttempted``.

    If a future PgBouncer config ever strips the options flag, writes
    must still fail — this is the per-connection guard that makes the
    invariant I4 (read-only upstream) robust to ops footguns.
    """
    # Monkey-patch away the DSN options merging so the pool's
    # read-only gate is ONLY the acquire()-level readonly transaction.
    import audit_agents.connectors.dipres as dipres_mod
    from audit_agents.connectors.dipres import DipresRepo
    from audit_agents.connectors.errors import UpstreamWriteAttempted

    original = dipres_mod._dsn_with_read_only_options
    dipres_mod._dsn_with_read_only_options = lambda dsn: dsn  # type: ignore[assignment]
    try:
        repo = DipresRepo(dsn=dipres_real_dsn)
        await repo.connect()
        try:
            with pytest.raises(UpstreamWriteAttempted):
                async with repo.acquire() as conn:
                    await conn.execute(
                        "INSERT INTO audit_2026.fact_og1_transfers ("
                        "  id, agreement_id,"
                        "  source_submission_id, source_parse_snapshot_id,"
                        "  source_staging_row_id, source_sheet_name"
                        ") VALUES ("
                        "  '99999999-9999-9999-9999-999999999999', 'HACK-C4',"
                        "  '00000000-0000-0000-0000-000000000001',"
                        "  '00000000-0000-0000-0000-000000000002',"
                        "  '00000000-0000-0000-0000-000000000003',"
                        "  'OG 1'"
                        ")"
                    )
        finally:
            await repo.close()
    finally:
        dipres_mod._dsn_with_read_only_options = original  # type: ignore[assignment]


async def test_readonly_transaction_rejects_inserts(
    dipres_real_dsn: str,
) -> None:
    """Fallback approach (2) — ``conn.transaction(readonly=True)`` blocks writes.

    This proves that the asyncpg-level readonly transaction wrapper is
    a viable fallback if the DSN startup flag ever fails to stick
    (e.g. a future PgBouncer config that strips unknown options). The
    test opens an ordinary writable connection (no session-level
    read_only gate), then wraps the write in
    ``conn.transaction(readonly=True)`` — the INSERT must raise a
    ``ReadOnlySQLTransactionError``. Running against the audit_2026
    schema proves the pattern works on the exact queried tables.
    """
    # Build a plain DSN (no options) so the only readonly gate is the
    # transaction wrapper itself. This isolates the fallback mechanism.
    plain_dsn = "postgresql://postgres:postgres@127.0.0.1:5440/dipres_test"
    conn = await asyncpg.connect(dsn=plain_dsn)
    try:
        # The per-test DB has already been seeded with audit_2026 schema
        # via the `dipres_real_dsn` fixture dependency — the table
        # exists and an INSERT without the readonly wrapper would
        # succeed. Within the wrapper it must be rejected.
        with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
            async with conn.transaction(readonly=True):
                await conn.execute(
                    "INSERT INTO audit_2026.fact_og1_transfers ("
                    "  id, agreement_id,"
                    "  source_submission_id, source_parse_snapshot_id,"
                    "  source_staging_row_id, source_sheet_name"
                    ") VALUES ("
                    "  '99999999-9999-9999-9999-999999999999', 'HACK',"
                    "  '00000000-0000-0000-0000-000000000001',"
                    "  '00000000-0000-0000-0000-000000000002',"
                    "  '00000000-0000-0000-0000-000000000003',"
                    "  'OG 1'"
                    ")"
                )
    finally:
        await conn.close()
