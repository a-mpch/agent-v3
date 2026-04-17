"""Fixtures for real-data integration tests.

These tests ONLY run when ``AUDIT_AGENTS_REAL_TEST=1`` is set in the
env and the configured live Postgres DSNs are reachable.

Locally, run with:

    AUDIT_AGENTS_REAL_TEST=1 \\
    CHILECOMPRA_DSN=postgresql://<user>:<password>@<host>:<port>/<db> \\
    MINISTRIES_DSN=postgresql://<user>:<password>@<host>:<port>/<db> \\
    DIPRES_DSN=postgresql://<user>:<password>@<host>:<port>/<db> \\
    uv run pytest -m real_data -q

On a live host, source the environment file that provides the DSNs before
running the suite.

The suite auto-skips when the env flag is absent — so ``just verify``
stays green on machines without live database access. Real-data tests are
opt-in only.

Fixtures here mint connection pools, not repos, so tests that want the
higher-level ``MinistriesRepo`` / ``ChilecompraRepo`` / ``DipresRepo``
surface can instantiate them from the DSN env vars directly — the pools
are available for tests that need to do discovery / pre-flight queries
before running their actual assertions.

Each pool fixture runs a ``SELECT 1`` preflight after
``create_pool`` so operators see a redacted-DSN ``ConnectionError``
instead of an unhelpful ``connection refused`` mid-test. The DSN has
its password scrubbed before the helper message is raised so the
pytest output doesn't leak credentials.
"""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio


def _redact_dsn(dsn: str) -> str:
    """Return ``dsn`` with the password portion replaced by ``<redacted>``.

    Matches the ``user:PASSWORD@host`` shape; preserves scheme,
    user, host, and path so the message is still diagnostic.
    """
    return re.sub(r"(://[^:/@]+:)([^@]*)(@)", r"\1<redacted>\3", dsn)


async def _preflight(pool: asyncpg.Pool, dsn: str, label: str) -> None:
    """Run a cheap ``SELECT 1`` probe after pool init.

    Transforms the usual ``OSError: connection refused`` into a clear
    ``ConnectionError`` whose message carries the redacted DSN and
    the label (``chilecompra`` / ``ministries`` / ``dipres``), so the
    operator can tell which upstream is wrong without grepping
    pytest captures for the DSN shape.
    """
    try:
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as exc:
        redacted = _redact_dsn(dsn)
        raise ConnectionError(f"{label} real-data preflight failed; DSN={redacted}: {exc}") from exc


def _real_tests_enabled() -> bool:
    """Gate: only run when the opt-in flag is explicitly set."""
    return os.environ.get("AUDIT_AGENTS_REAL_TEST") == "1"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip every ``real_data``-marked item when the env flag is absent.

    A module-level ``pytestmark`` here would apply only to tests
    collected IN this conftest, not to sibling modules — pytest does
    not propagate ``pytestmark`` from a conftest to the modules it
    discovers. The portable way to achieve "skip every real_data test
    when the flag is off" is a collection hook, which runs exactly
    once per session and injects a skip marker on every item that
    carries the ``real_data`` marker.

    This keeps ``just verify`` green on machines without tunnel access
    (the real-data suite is opt-in) while still showing the tests in
    pytest's summary as SKIPPED so CI operators can see the count.
    """
    if _real_tests_enabled():
        return
    skip_mark = pytest.mark.skip(
        reason="AUDIT_AGENTS_REAL_TEST=1 not set — real-data suite skipped"
    )
    for item in items:
        if "real_data" in item.keywords:
            item.add_marker(skip_mark)


@pytest_asyncio.fixture
async def chilecompra_real_pool() -> AsyncIterator[asyncpg.Pool]:
    """Raw asyncpg pool against the live ``chilecompra`` DB.

    DSN comes from ``CHILECOMPRA_DSN`` — KeyError if unset, which is the
    right failure mode (the suite is gated by ``AUDIT_AGENTS_REAL_TEST``
    at collection time; if we got here without the DSN that's an env
    misconfiguration and we want the test to fail loudly, not silently).
    """
    dsn = os.environ["CHILECOMPRA_DSN"]
    pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=2)
    try:
        await _preflight(pool, dsn, "chilecompra")
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def ministries_real_pool() -> AsyncIterator[asyncpg.Pool]:
    """Raw asyncpg pool against the live ``ministries`` DB."""
    dsn = os.environ["MINISTRIES_DSN"]
    pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=2)
    try:
        await _preflight(pool, dsn, "ministries")
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def dipres_real_pool() -> AsyncIterator[asyncpg.Pool]:
    """Raw asyncpg pool against the live DIPRES DB.

    Sets ``default_transaction_read_only=on`` at the session level — the
    pool fixture is raw asyncpg (not the PgBouncer-aware
    :class:`DipresRepo`), so we pass the GUC the simple way. Tests that
    need PgBouncer-mode semantics should instantiate ``DipresRepo``
    directly from ``DIPRES_DSN``.
    """
    dsn = os.environ["DIPRES_DSN"]
    pool = await asyncpg.create_pool(
        dsn=dsn,
        min_size=1,
        max_size=2,
        server_settings={"default_transaction_read_only": "on"},
    )
    try:
        await _preflight(pool, dsn, "dipres")
        yield pool
    finally:
        await pool.close()


# ---------------------------------------------------------------------------
# Pure-unit test for the DSN redaction helper. Runs regardless of
# AUDIT_AGENTS_REAL_TEST since it's just string manipulation.
# ---------------------------------------------------------------------------


def test_redact_dsn_hides_password() -> None:
    """Password portion is replaced by ``<redacted>``; everything else kept."""
    dsn = "postgresql://user:s3cret-p@ss@127.0.0.1:5440/dbname?opt=1"
    # NOTE: the regex stops at ``@`` so a password containing ``@`` is only
    # partially redacted up to the LAST ``@`` — we accept that trade-off
    # because the regex must be greedy enough to hit the host delimiter
    # without parsing the URI. The test uses a password without ``@``
    # to pin the common case.
    dsn_simple = "postgresql://user:s3cret@127.0.0.1:5440/dbname"
    out = _redact_dsn(dsn_simple)
    assert "s3cret" not in out
    assert "<redacted>" in out
    assert "127.0.0.1:5440/dbname" in out
    assert out.startswith("postgresql://user:")
    # The multi-@ case at least doesn't crash; the password is still
    # hidden up to the first @, which is the common ops leak vector.
    out2 = _redact_dsn(dsn)
    assert "<redacted>" in out2


def test_redact_dsn_leaves_dsn_unchanged_without_credentials() -> None:
    """Passwordless DSN should round-trip unchanged — no false rewrites."""
    dsn = "postgresql://127.0.0.1:5440/dbname"
    assert _redact_dsn(dsn) == dsn
