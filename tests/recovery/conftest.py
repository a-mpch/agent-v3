"""Recovery test fixtures.

Recovery tests (kill -9 → lease expires → same job
re-dequeued → completed stages skipped) reuse the app schema
plus the shared canned-output / mock-runner helpers from
`tests/pool/conftest.py`. We re-declare the DB fixtures here because
pytest-postgresql factories are scoped to the module they're declared
in; sharing one DB across two test packages would risk Janitor name
collisions.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import pytest_asyncio
from pytest_postgresql import factories

from audit_agents.schemas import (
    CouncilOpinion,
    OrderAnalysis,
    ProviderProfile,
    Severity,
    TransferReport,
    UboReport,
)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


# ---------------------------------------------------------------------------
# Isolated app DB — distinct name from the pool suite to avoid Janitor clash.
# ---------------------------------------------------------------------------


recovery_phase8_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_recovery_phase8_test",
)
recovery_phase8_db = factories.postgresql("recovery_phase8_proc")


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


@pytest.fixture
def seeded_recovery_db(recovery_phase8_db: object) -> object:
    files = (
        "005_provider_jobs.sql",
        "003_pipeline_state.sql",
        "004_audit_results.sql",
        "006_harness_meters.sql",
        "007_llm_cache.sql",
        "008_pipeline_state_extend.sql",
    )
    with recovery_phase8_db.cursor() as cur:  # type: ignore[attr-defined]
        for name in files:
            path = MIGRATIONS_DIR / name
            assert path.exists(), f"missing migration: {path}"
            cur.execute(_read_up(path))
    recovery_phase8_db.commit()  # type: ignore[attr-defined]
    return recovery_phase8_db


@pytest.fixture
def app_dsn(seeded_recovery_db: object) -> str:
    info = seeded_recovery_db.info  # type: ignore[attr-defined]
    return f"postgresql://{info.user}:postgres@{info.host}:{info.port}/{info.dbname}"


@pytest_asyncio.fixture
async def app_pool(app_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    from audit_agents.queue.pool import open_app_pool

    p = await open_app_pool(app_dsn)
    try:
        yield p
    finally:
        await p.close()


# ---------------------------------------------------------------------------
# Canned outputs + mock runner — mirrors tests/pool/conftest.py (we keep
# each subtree self-contained rather than share a top-level tests helper,
# which would drag every subtree into its import graph).
# ---------------------------------------------------------------------------


def canned_outputs(rut: str) -> dict[str, Any]:
    op = CouncilOpinion(
        personality="contrarian",
        persona_name="Johannes",
        model="litellm/xai/grok-4.20-reasoning",
        round=1,
        severity=Severity.LOW,
        reasoning="r",
    )
    return {
        "order_analyzer": OrderAnalysis(
            supplier_rut=rut,
            fiscal_year=2025,
            total_orders_reviewed=1,
            flagged=[],
        ),
        "ubo_researcher": UboReport(
            supplier_rut=rut,
            status="resolved",
            owners=[],
            family_conflicts=[],
            notes="",
        ),
        "dipres_xref": TransferReport(
            supplier_rut=rut,
            fiscal_year=2025,
            total_dipres_clp=0,
            matched_counterpart_clp=0,
            mismatches=[],
            notes="",
        ),
        "council_contrarian": op,
        "council_multiperspective": op.model_copy(
            update={"personality": "multiperspective", "persona_name": "Alex Rivera"}
        ),
        "council_strategic": op.model_copy(
            update={"personality": "strategic", "persona_name": "Ava Sterling"}
        ),
        "summarizer": ProviderProfile(
            supplier_rut=rut,
            supplier_name=rut,
            fiscal_year=2025,
            aggregate_severity=Severity.LOW,
            narrative="n",
            evidence_refs=[],
            recommended_actions=[],
        ),
    }


def make_mock_runner(
    *,
    stage_dollars: float = 0.01,
    slow_stage: str | None = None,
    slow_delay_seconds: float = 0.0,
    rut: str = "11111111-1",
) -> Any:
    class _FakeRunResult:
        def __init__(self, out: Any, dollars: float) -> None:
            self.final_output = out
            self.dollars = dollars

    outs = canned_outputs(rut)

    async def _run(agent: Any, _prompt: str, **_kwargs: Any) -> Any:
        if agent.name == slow_stage and slow_delay_seconds > 0:
            await asyncio.sleep(slow_delay_seconds)
        return _FakeRunResult(outs[agent.name], stage_dollars)

    return _run


__all__ = [
    "Decimal",
    "canned_outputs",
    "make_mock_runner",
]
