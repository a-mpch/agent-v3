"""Pipeline test fixtures.

Pipeline tests own their own audit-agents Postgres (pipeline_state,
audit_results, provider_jobs). We re-use the chilecompra docker
container as the host and put the pipeline tables in a separate
`audit_agents_test` database alongside `chilecompra_test`. The
pytest-postgresql `postgresql_noproc` + `postgresql` factory pair gives
us Janitor-managed create/drop per test.

Migrations 003 (pipeline_state) and 004 (audit_results) are applied to
the fresh DB on every test; additionally a minimal provider_jobs table
is applied for cost-cap tests that set `provider_jobs.status = 'cost_exceeded'`.
The full provider_jobs DDL (with leases, advisory-lock fields) lands in
the app schema.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from pytest_postgresql import factories

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


# ---------------------------------------------------------------------------
# audit_agents DB fixture — rides on the chilecompra container.
# ---------------------------------------------------------------------------


audit_agents_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_test",
)
audit_agents_db = factories.postgresql("audit_agents_proc")


# ---------------------------------------------------------------------------
# Seed env vars so `Settings()` validates.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _seed_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XAI_API_KEY", "test-xai-key")
    monkeypatch.setenv("DEQUIENES_API_KEY", "test-dq-key")
    monkeypatch.setenv(
        "CHILECOMPRA_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5435/chilecompra_test",
    )
    monkeypatch.setenv(
        "MINISTRIES_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5439/ministries_test",
    )
    monkeypatch.setenv(
        "DIPRES_DSN",
        "postgresql://postgres:postgres@127.0.0.1:5440/dipres_test",
    )
    try:
        from audit_agents.agents import _load_settings

        _load_settings.cache_clear()
    except ImportError:
        pass
    yield
    try:
        from audit_agents.agents import _load_settings

        _load_settings.cache_clear()
    except ImportError:
        pass


# ---------------------------------------------------------------------------
# Migration applicator — mirrors tests/agents/test_migrations_apply.py logic.
# ---------------------------------------------------------------------------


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


# Minimal provider_jobs DDL for tests that do not need the full queue table.
_PROVIDER_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS provider_jobs (
    id             BIGSERIAL PRIMARY KEY,
    audit_run_id   UUID NOT NULL,
    supplier_rut   TEXT NOT NULL,
    fiscal_year    INT  NOT NULL,
    priority       INT  NOT NULL DEFAULT 5,
    status         TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','done','failed','cost_exceeded')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


@pytest.fixture
def seeded_pipeline_db(audit_agents_db: object) -> object:
    """Apply 003 + 004 + provider_jobs to a fresh audit-agents DB."""
    m003 = MIGRATIONS_DIR / "003_pipeline_state.sql"
    m004 = MIGRATIONS_DIR / "004_audit_results.sql"
    assert m003.exists(), f"missing migration: {m003}"
    assert m004.exists(), f"missing migration: {m004}"

    with audit_agents_db.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(_PROVIDER_JOBS_DDL)
        cur.execute(_read_up(m003))
        cur.execute(_read_up(m004))
    audit_agents_db.commit()  # type: ignore[attr-defined]
    return audit_agents_db


@pytest.fixture
def audit_agents_dsn(seeded_pipeline_db: object) -> str:
    info = seeded_pipeline_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


# ---------------------------------------------------------------------------
# Heartbeat fixture — applies the full provider_jobs DDL
# (migration 005) alongside the Phase-6 pipeline_state + audit_results
# tables so `run_provider_pipeline` with `heartbeat_pool=...` can renew
# leases against `provider_jobs.lease_expires_at`.
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded_phase7_db(audit_agents_db: object) -> object:
    m003 = MIGRATIONS_DIR / "003_pipeline_state.sql"
    m004 = MIGRATIONS_DIR / "004_audit_results.sql"
    m005 = MIGRATIONS_DIR / "005_provider_jobs.sql"
    m006 = MIGRATIONS_DIR / "006_harness_meters.sql"
    m007 = MIGRATIONS_DIR / "007_llm_cache.sql"
    m008 = MIGRATIONS_DIR / "008_pipeline_state_extend.sql"
    for m in (m003, m004, m005, m006, m007, m008):
        assert m.exists(), f"missing migration: {m}"

    with audit_agents_db.cursor() as cur:  # type: ignore[attr-defined]
        # Order matters — migration 005 creates provider_jobs BEFORE
        # migration 003's pipeline_state, so the Phase-7 FK 008 can land.
        cur.execute(_read_up(m005))
        cur.execute(_read_up(m003))
        cur.execute(_read_up(m004))
        cur.execute(_read_up(m006))
        cur.execute(_read_up(m007))
        cur.execute(_read_up(m008))  # adds FK pipeline_state.job_id -> provider_jobs.id
    audit_agents_db.commit()  # type: ignore[attr-defined]
    return audit_agents_db


@pytest.fixture
def app_dsn(seeded_phase7_db: object) -> str:
    info = seeded_phase7_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"
