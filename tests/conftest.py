"""Session conftest — pytest-postgresql wiring for the three upstream DBs.

These tests target the **already-running Docker Postgres containers** on
ports 5435 / 5439 / 5440 (`just up`), not a pytest-spawned Postgres.
`pytest-postgresql` supports this pattern via the `postgresql_noproc`
factory, which points at an external Postgres server; the companion
`postgresql` factory then drops and recreates the target database
per-test (Janitor mode), so every connector test starts from a clean
slate before its schema-seeding fixture runs.

A one-time setup step has already created the three test databases:

    CREATE DATABASE chilecompra_test;   -- in container audit-agents-chilecompra
    CREATE DATABASE ministries_test;    -- in container audit-agents-ministries
    CREATE DATABASE dipres_test;        -- in container audit-agents-dipres

See `tests/README.md` for the provisioning incantation; future phases
that re-create the volumes must re-run it.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from pytest_postgresql import factories

# ---------------------------------------------------------------------------
# Eager import of modules that register process-global singletons.
#
# `audit_agents.obs.metrics` creates Prometheus Counters / Histograms on
# the default `REGISTRY`. The snapshot/restore fixture below removes
# modules from `sys.modules`, but it cannot unregister the surviving
# collectors — so any test that re-imports `obs.metrics` AFTER the
# snapshot crashes with "Duplicated timeseries in CollectorRegistry".
#
# Importing it here — at conftest load time, before any autouse fixture
# snapshot runs — guarantees the module is in every snapshot and therefore
# always survives cleanup via the snapshot restore. The alternative (make
# `obs.metrics` re-entrant against duplicate registration) touches Phase-9
# code that isn't otherwise broken; the conftest-level eager import is a
# two-line Phase-10 change that keeps Phase-9 semantics unchanged.
# ---------------------------------------------------------------------------
import audit_agents.obs.metrics as _seed_obs_metrics  # noqa: F401

# ---------------------------------------------------------------------------
# sys.modules snapshot — defends later tests against state leaks from
# `test_no_socket_during_package_import`, which deletes every
# `audit_agents.*` entry and re-imports. Without this, any test module
# that bound `from audit_agents.X import Y` at the top ends up pointing
# at a now-dead class whose internal references (e.g., the
# `circuit.monotonic` symbol used by `CircuitBreaker`) no longer line up
# with the fresh re-imported module — making `monkeypatch.setattr(
# circuit_mod, "monotonic", ...)` in Phase-2 tests a no-op. The fixture
# is autouse + session-scoped; cost is one shallow dict snapshot.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _restore_audit_agents_modules() -> Iterator[None]:
    snapshot = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "audit_agents" or name.startswith("audit_agents.")
    }
    try:
        yield
    finally:
        # Remove any stale references introduced by the test, then restore
        # the pre-test snapshot — this keeps module identity stable across
        # subsequent tests.
        for name in list(sys.modules):
            if (
                name == "audit_agents" or name.startswith("audit_agents.")
            ) and name not in snapshot:
                del sys.modules[name]
        for name, mod in snapshot.items():
            sys.modules[name] = mod


# ---------------------------------------------------------------------------
# Process fixtures (no-proc — we point at the docker containers).
# ---------------------------------------------------------------------------

chilecompra_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="chilecompra_test",
)
ministries_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5439,
    user="postgres",
    password="postgres",
    dbname="ministries_test",
)
dipres_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5440,
    user="postgres",
    password="postgres",
    dbname="dipres_test",
)

# ---------------------------------------------------------------------------
# Client fixtures — ephemeral psycopg connection + Janitor-managed DB.
# ---------------------------------------------------------------------------

chilecompra_db = factories.postgresql("chilecompra_proc")
ministries_db = factories.postgresql("ministries_proc")
dipres_db = factories.postgresql("dipres_proc")


# ---------------------------------------------------------------------------
# Schema-application helper — applies a fixture SQL file to the per-test DB.
# ---------------------------------------------------------------------------

_SCHEMA_DIR = Path(__file__).parent / "fixtures" / "schema"


def _apply_schema(conn: object, filename: str) -> None:
    """Execute the named SQL file against `conn` (a psycopg.Connection)."""
    sql = (_SCHEMA_DIR / filename).read_text(encoding="utf-8")
    # psycopg3 Connection — execute + commit.
    with conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(sql)
    conn.commit()  # type: ignore[attr-defined]


@pytest.fixture
def chilecompra_seeded(chilecompra_db: object) -> object:
    _apply_schema(chilecompra_db, "chilecompra.sql")
    return chilecompra_db


@pytest.fixture
def ministries_seeded(ministries_db: object) -> object:
    _apply_schema(ministries_db, "ministries.sql")
    return ministries_db


@pytest.fixture
def ministries_real_seeded(ministries_db: object) -> object:
    """Janitor-scoped DB seeded with real-schema ``ubo_paths`` +
    ``provider_alerts`` (live-schema probe 2026-04-20). Used by real-schema
    tests of ``MinistriesRepo.ubo_paths_real`` / ``provider_alerts_real``.
    Independent of the fixture-shape seed in ``ministries.sql`` — a
    given test asks for one or the other, never both.
    """
    _apply_schema(ministries_db, "ministries_real.sql")
    return ministries_db


@pytest.fixture
def ministries_providers_real_seeded(ministries_db: object) -> object:
    """Janitor-scoped DB seeded with real-schema ``providers`` table
    (live-schema probe 2026-04-20). Used by tests of
    ``MinistriesRepo.list_providers_real`` / ``resolve_supplier_code``.

    Independent of the ``ubo_paths`` / ``provider_alerts`` seed — a
    given test picks exactly one of the three ministries real-schema
    fixtures (providers / ubo_paths+alerts / fixture shape). Keeping
    them separate keeps each test's seed minimal and assertion
    surface narrow.
    """
    _apply_schema(ministries_db, "ministries_providers_real.sql")
    return ministries_db


@pytest.fixture
def chilecompra_real_seeded(chilecompra_db: object) -> object:
    """Janitor-scoped DB seeded with real-schema ``purchase_orders``
    (live-schema probe 2026-04-20). Used by tests of
    ``ChilecompraRepo.get_provider_orders_real``. Independent of the
    fixture-shape seed in ``chilecompra.sql`` — a given test asks for
    one or the other, never both.
    """
    _apply_schema(chilecompra_db, "chilecompra_real.sql")
    return chilecompra_db


@pytest.fixture
def dipres_seeded(dipres_db: object) -> object:
    _apply_schema(dipres_db, "dipres.sql")
    return dipres_db


@pytest.fixture
def dipres_real_seeded(dipres_db: object) -> object:
    """Janitor-scoped DB seeded with real-schema ``audit_2026.fact_og1_transfers``
    + ``audit_2026.fact_og2_procurement`` (live-schema probe 2026-04-17).
    Used by tests of ``DipresRepo.get_transfers_by_counterpart_real`` /
    ``DipresRepo.get_procurement_by_supplier_real``.

    Independent of the fixture-shape seed in ``dipres.sql`` — a given
    test asks for one or the other, never both. The real DDL lives under
    the ``audit_2026`` schema so queries qualify the relation name
    exactly as production SQL does.
    """
    _apply_schema(dipres_db, "dipres_real.sql")
    return dipres_db


# ---------------------------------------------------------------------------
# DSN helpers — repos construct asyncpg pools against the same DB the
# Janitor just provisioned. We return full DSN strings for clarity.
# ---------------------------------------------------------------------------


@pytest.fixture
def chilecompra_dsn(chilecompra_seeded: object) -> str:
    return "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra_test"


@pytest.fixture
def ministries_dsn(ministries_seeded: object) -> str:
    return "postgresql://postgres:postgres@127.0.0.1:5439/ministries_test"


@pytest.fixture
def ministries_real_dsn(ministries_real_seeded: object) -> str:
    """DSN for a per-test DB seeded with the real-schema fixture.

    Separate from ``ministries_dsn`` on purpose — same Janitor,
    different DDL. Each test depends on exactly one seed.
    """
    return "postgresql://postgres:postgres@127.0.0.1:5439/ministries_test"


@pytest.fixture
def ministries_providers_real_dsn(
    ministries_providers_real_seeded: object,
) -> str:
    """DSN for a per-test DB seeded with the real ``providers`` table.

    Separate DSN fixture (same host/port) so the Janitor drops the DB
    before applying ``ministries_providers_real.sql`` — no collision
    with the ``ubo_paths`` / ``provider_alerts`` seed.
    """
    return "postgresql://postgres:postgres@127.0.0.1:5439/ministries_test"


@pytest.fixture
def chilecompra_real_dsn(chilecompra_real_seeded: object) -> str:
    """DSN for a per-test DB seeded with real-schema ``purchase_orders``.

    Separate from ``chilecompra_dsn`` on purpose — same Janitor,
    different DDL. Each test picks exactly one of the two chilecompra
    seeds.
    """
    return "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra_test"


@pytest.fixture
def dipres_dsn(dipres_seeded: object) -> str:
    return "postgresql://postgres:postgres@127.0.0.1:5440/dipres_test"


@pytest.fixture
def dipres_real_dsn(dipres_real_seeded: object) -> str:
    """DSN for a per-test DB seeded with real-schema DIPRES fact tables.

    Separate from ``dipres_dsn`` on purpose — same Janitor, different
    DDL. Each test picks exactly one of the two DIPRES seeds.
    """
    return "postgresql://postgres:postgres@127.0.0.1:5440/dipres_test"


# ---------------------------------------------------------------------------
# App DB — shared by tests/queue and tests/cache. Declared once at
# the session-top conftest to avoid duplicate Janitor definitions colliding
# on the same template DB name (psycopg.errors.DuplicateDatabase).
# ---------------------------------------------------------------------------


app_db_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_app_test",
)
app_db = factories.postgresql("app_db_proc")


_APP_MIGRATIONS = (
    "005_provider_jobs.sql",
    "006_harness_meters.sql",
    "007_llm_cache.sql",
)


def _read_up(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    up_idx = next(
        (i for i, line in enumerate(lines) if line.strip().lower().startswith("-- up:")),
        None,
    )
    down_idx = next(
        (i for i, line in enumerate(lines) if line.strip().lower().startswith("-- down:")),
        None,
    )
    if up_idx is not None and down_idx is not None:
        return "\n".join(lines[up_idx + 1 : down_idx])
    if down_idx is not None:
        return "\n".join(lines[:down_idx])
    return text


_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


@pytest.fixture
def seeded_app_db(app_db: object) -> object:
    """Apply Phase-7 migrations (005/006/007) to a fresh audit_agents_app_test DB."""
    with app_db.cursor() as cur:  # type: ignore[attr-defined]
        for name in _APP_MIGRATIONS:
            path = _MIGRATIONS_DIR / name
            assert path.exists(), f"missing migration: {path}"
            cur.execute(_read_up(path))
    app_db.commit()  # type: ignore[attr-defined]
    return app_db


@pytest.fixture
def app_dsn(seeded_app_db: object) -> str:
    info = seeded_app_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"
