"""Pool test fixtures.

The worker pool needs the full Phase-7 app schema (provider_jobs +
pipeline_state + audit_results + harness_meters + llm_cache) so
`run_pool` can drain end-to-end. We mirror the `seeded_phase7_db`
layout from `tests/pipeline/conftest.py` rather than share the fixture
across packages — pytest-postgresql fixtures are tied to the module
they are declared in.

A deterministic mock runner (fixed-latency, canned stage outputs) is
exposed so each test can focus on the supervisor semantics rather than
re-specifying the five-stage pipeline shape.
"""

from __future__ import annotations

import asyncio
import uuid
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
# Isolated app DB — rides on the chilecompra container, Janitor-managed.
# ---------------------------------------------------------------------------


pool_phase8_proc = factories.postgresql_noproc(
    host="127.0.0.1",
    port=5435,
    user="postgres",
    password="postgres",
    dbname="audit_agents_pool_phase8_test",
)
pool_phase8_db = factories.postgresql("pool_phase8_proc")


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
def seeded_pool_db(pool_phase8_db: object) -> object:
    """Apply Phase-7 migrations to a fresh DB."""
    files = (
        "005_provider_jobs.sql",
        "003_pipeline_state.sql",
        "004_audit_results.sql",
        "006_harness_meters.sql",
        "007_llm_cache.sql",
        "008_pipeline_state_extend.sql",
    )
    with pool_phase8_db.cursor() as cur:  # type: ignore[attr-defined]
        for name in files:
            path = MIGRATIONS_DIR / name
            assert path.exists(), f"missing migration: {path}"
            cur.execute(_read_up(path))
    pool_phase8_db.commit()  # type: ignore[attr-defined]
    return pool_phase8_db


@pytest.fixture
def app_dsn(seeded_pool_db: object) -> str:
    info = seeded_pool_db.info  # type: ignore[attr-defined]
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
# Canned outputs + mock runners shared by every pool test.
# ---------------------------------------------------------------------------


def canned_outputs(rut: str) -> dict[str, Any]:
    council_op = CouncilOpinion(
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
        "council_contrarian": council_op,
        "council_multiperspective": council_op.model_copy(
            update={"personality": "multiperspective", "persona_name": "Alex Rivera"}
        ),
        "council_strategic": council_op.model_copy(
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
    stage_delay_seconds: float = 0.0,
    stage_dollars: float = 0.01,
    rut_outputs: dict[str, dict[str, Any]] | None = None,
    slow_stage: str | None = None,
    slow_delay_seconds: float = 0.0,
) -> Any:
    """Deterministic mock `run_agent` callable.

    * `rut_outputs` keys by `supplier_rut`; if absent a single-RUT lookup
      is built on the fly from the agent's own `.name` attribute.
    * When `slow_stage` is set, any agent whose name equals that string
      sleeps `slow_delay_seconds` before returning — used by the
      SIGTERM-drain and kill-9 tests to force a predictable mid-stage
      window.
    """

    class _FakeRunResult:
        def __init__(self, out: Any, dollars: float) -> None:
            self.final_output = out
            self.dollars = dollars

    async def _run(agent: Any, prompt: str, **_kwargs: Any) -> Any:
        # Identify supplier_rut from the prompt for multi-RUT tests.
        if rut_outputs is not None:
            rut = _rut_from_prompt(prompt, rut_outputs)
            outs = rut_outputs[rut]
        else:
            outs = canned_outputs("11111111-1")
        if agent.name == slow_stage and slow_delay_seconds > 0:
            await asyncio.sleep(slow_delay_seconds)
        elif stage_delay_seconds > 0:
            await asyncio.sleep(stage_delay_seconds)
        return _FakeRunResult(outs[agent.name], stage_dollars)

    return _run


def _rut_from_prompt(prompt: str, rut_outputs: dict[str, Any]) -> str:
    # The pipeline's stage prompts embed `supplier_rut=<rut>` literally.
    for rut in rut_outputs:
        if rut in prompt:
            return rut
    # Fallback — take the first key.
    return next(iter(rut_outputs))


async def enqueue_fixture_jobs(
    pool: asyncpg.Pool, *, ruts: list[str], run_id: uuid.UUID | None = None
) -> list[int]:
    """Insert `len(ruts)` queued jobs and return their ids."""
    if run_id is None:
        run_id = uuid.uuid4()
    ids: list[int] = []
    async with pool.acquire() as conn:
        for rut in ruts:
            row = await conn.fetchrow(
                """
                INSERT INTO provider_jobs (audit_run_id, supplier_rut, fiscal_year, priority)
                VALUES ($1, $2, $3, $4)
                RETURNING id
                """,
                run_id,
                rut,
                2025,
                5,
            )
            assert row is not None
            ids.append(int(row["id"]))
    return ids


__all__ = [
    "Decimal",
    "canned_outputs",
    "enqueue_fixture_jobs",
    "make_mock_runner",
]
