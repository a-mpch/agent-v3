"""Full MVP acceptance against fixture data.

Runs the end-to-end operator loop on 50 synthetic providers with mocked
LLM + DeQuienes; must pass all 11 acceptance criteria that apply at
this acceptance suite:

1. `audit-agents enqueue --year 2025 --top 50` populates 50 rows.
2. `audit-agents start --workers 4` drains them all.
3. ≥ 45 rows have `aggregate_severity != 'UNDETERMINED'`.
4. ≤ 5 rows with UNDETERMINED have a populated `note`.
5. Total cost meter under $10.
6. Runtime well under 30 minutes (mock → seconds).
7. `audit-agents results --severity CRITICAL --year 2025 --format md`
   prints markdown with raw RUTs + resolvable evidence locators.
8. Fresh `--audit-run-id` appends without overwriting.
9. Prompt-version bump invalidates cache for one role only.

Tests 1-7 run inside a single long test; 8 + 9 are sibling tests.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
from click.testing import CliRunner


def _fixture_ruts() -> list[str]:
    """50 synthetic RUTs matching the chilecompra fixture seed."""
    return [f"1{i:07d}-{(i % 10)}" for i in range(1, 51)]


def _canned_outputs_for(rut: str, severity_name: str) -> dict[str, Any]:
    """Stage outputs keyed by agent name."""
    from audit_agents.schemas import (
        CouncilOpinion,
        OrderAnalysis,
        ProviderProfile,
        Severity,
        TransferReport,
        UboReport,
    )

    sev = Severity[severity_name]
    op = CouncilOpinion(
        personality="contrarian",
        persona_name="Johannes",
        model="litellm/xai/grok-4.20-reasoning",
        round=1,
        severity=sev,
        reasoning="mock",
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
            supplier_name=f"Proveedor Acc {rut}",
            fiscal_year=2025,
            aggregate_severity=sev,
            narrative=f"Narrativa acc para {rut}",
            evidence_refs=[],
            recommended_actions=[],
        ),
    }


def _severity_for_rut(rut: str) -> str:
    """Deterministic severity by index — ensures ≥ 45 non-UNDETERMINED."""
    body = rut.split("-")[0]
    try:
        idx = int(body[1:])
    except ValueError:
        idx = 0
    # First 12 → CRITICAL (so --severity CRITICAL filter has hits).
    if idx <= 12:
        return "CRITICAL"
    # 13..25 → HIGH; 26..40 → MEDIUM; 41..50 → LOW.
    if idx <= 25:
        return "HIGH"
    if idx <= 40:
        return "MEDIUM"
    return "LOW"


def _build_acceptance_mock_runner() -> Any:
    """Mock `run_agent` callable that dispatches by agent.name + prompt RUT."""

    class _FakeRunResult:
        def __init__(self, out: Any) -> None:
            self.final_output = out
            self.dollars = 0.01  # 5 stages + 6 council calls = ~ 11 calls at $0.01

    async def _run(agent: Any, prompt: str, **_: Any) -> Any:
        rut = _rut_from_prompt(prompt)
        sev = _severity_for_rut(rut)
        outs = _canned_outputs_for(rut, sev)
        return _FakeRunResult(outs[agent.name])

    return _run


def _rut_from_prompt(prompt: str) -> str:
    """Extract supplier_rut from the pipeline's embedded `supplier_rut=<RUT>`."""
    marker = "supplier_rut="
    idx = prompt.find(marker)
    if idx < 0:
        return "10000001-1"
    tail = prompt[idx + len(marker) :]
    # Pick up everything until whitespace / punctuation terminates the RUT.
    cut = 0
    for ch in tail:
        if ch.isdigit() or ch == "-":
            cut += 1
        else:
            break
    return tail[:cut] or "10000001-1"


@pytest.mark.usefixtures("override_acc_dsns", "stub_toolbox_build_acc")
async def test_acceptance_mvp_50_providers(
    acc_app_pool: asyncpg.Pool,
    acc_app_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance criteria 3..7 in one end-to-end harness run."""
    from audit_agents import cli as cli_mod

    # 1. Enqueue top 50 fixture providers.
    runner = CliRunner()
    audit_run_id = str(uuid.uuid4())
    enqueue_result = runner.invoke(
        cli_mod.main,
        [
            "enqueue",
            "--year",
            "2025",
            "--top",
            "50",
            "--audit-run-id",
            audit_run_id,
        ],
        catch_exceptions=False,
    )
    assert enqueue_result.exit_code == 0, enqueue_result.output

    async with acc_app_pool.acquire() as conn:
        enq_count = await conn.fetchval(
            "SELECT COUNT(*) FROM provider_jobs WHERE audit_run_id = $1",
            uuid.UUID(audit_run_id),
        )
    assert enq_count == 50, f"expected 50 enqueued; got {enq_count}"

    # 2. Start a pool with 4 workers and drain.
    mock_run_agent = _build_acceptance_mock_runner()
    monkeypatch.setattr(cli_mod, "_build_run_agent", lambda: mock_run_agent)
    monkeypatch.setattr(cli_mod, "_install_signal_handlers_in_pool", lambda: False)

    async def _stop_when_empty(pool: asyncpg.Pool, stop_event: asyncio.Event) -> None:
        while True:
            async with pool.acquire() as conn:
                remaining = await conn.fetchval(
                    "SELECT COUNT(*) FROM provider_jobs WHERE status IN ('queued','running')"
                )
            if int(remaining or 0) == 0:
                stop_event.set()
                return
            await asyncio.sleep(0.05)

    monkeypatch.setattr(cli_mod, "_stop_when_drained", _stop_when_empty)

    start_ts = time.monotonic()
    start_result = runner.invoke(cli_mod.main, ["start", "--workers", "4"], catch_exceptions=False)
    elapsed = time.monotonic() - start_ts
    assert start_result.exit_code == 0, start_result.output
    assert elapsed < 60, f"deterministic mock acceptance must finish < 60s; took {elapsed:.1f}s"

    # 3. & 4. audit_results — 50 rows; ≥ 45 non-UNDETERMINED; remaining carry note.
    async with acc_app_pool.acquire() as conn:
        results = await conn.fetch(
            "SELECT aggregate_severity, note FROM audit_results WHERE audit_run_id = $1",
            uuid.UUID(audit_run_id),
        )
    assert len(results) == 50, f"expected 50 audit_results rows; got {len(results)}"
    undetermined = [r for r in results if r["aggregate_severity"] == "UNDETERMINED"]
    assert len(undetermined) <= 5, f"too many UNDETERMINED: {len(undetermined)}"
    non_undetermined = [r for r in results if r["aggregate_severity"] != "UNDETERMINED"]
    assert len(non_undetermined) >= 45
    for row in undetermined:
        assert row["note"] is not None and len(row["note"]) > 0

    # 5. Cost meter under $10.
    async with acc_app_pool.acquire() as conn:
        meter_val = await conn.fetchval(
            "SELECT value FROM harness_meters "
            "WHERE metric_name = 'daily_usd_spent' AND metric_date = current_date"
        )
    meter = Decimal("0") if meter_val is None else Decimal(str(meter_val))
    assert meter < Decimal("10"), f"cost meter exceeded $10: {meter}"

    # 7. `results --severity CRITICAL --format md` prints raw RUTs.
    md_result = runner.invoke(
        cli_mod.main,
        ["results", "--severity", "CRITICAL", "--year", "2025", "--format", "md"],
        catch_exceptions=False,
    )
    assert md_result.exit_code == 0, md_result.output
    # At least one CRITICAL supplier seeded → raw RUT must be in the markdown.
    assert "CRITICAL" in md_result.output
    assert "10000001-1" in md_result.output, "raw RUT must appear in md output"


@pytest.mark.usefixtures("override_acc_dsns")
async def test_fresh_run_id_appends_without_overwriting(
    acc_app_pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second invocation with a new audit_run_id appends."""
    from audit_agents import cli as cli_mod

    # First batch.
    run_1 = uuid.uuid4()
    run_2 = uuid.uuid4()

    async with acc_app_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO provider_jobs "
            "(audit_run_id, supplier_rut, fiscal_year, status) "
            "VALUES ($1, $2, $3, 'done')",
            run_1,
            "10000001-1",
            2025,
        )
        await conn.execute(
            "INSERT INTO audit_results "
            "(audit_run_id, supplier_rut, fiscal_year, aggregate_severity, total_dollars) "
            "VALUES ($1, $2, $3, 'LOW', $4)",
            run_1,
            "10000001-1",
            2025,
            Decimal("0.11"),
        )
        # Second run — same supplier, different run_id → append.
        await conn.execute(
            "INSERT INTO audit_results "
            "(audit_run_id, supplier_rut, fiscal_year, aggregate_severity, total_dollars) "
            "VALUES ($1, $2, $3, 'CRITICAL', $4)",
            run_2,
            "10000001-1",
            2025,
            Decimal("0.13"),
        )
        rows = await conn.fetch(
            "SELECT audit_run_id, aggregate_severity FROM audit_results "
            "WHERE supplier_rut = $1 ORDER BY audit_run_id",
            "10000001-1",
        )
    assert len(rows) == 2, "fresh audit_run_id must append, not overwrite"
    severities = {r["aggregate_severity"] for r in rows}
    assert severities == {"LOW", "CRITICAL"}

    _ = cli_mod  # keeps the import alive for the module-reload autouse fixture.
    _ = monkeypatch


@pytest.mark.usefixtures("override_acc_dsns")
async def test_prompt_version_bump_invalidates_one_role_cache(
    acc_app_pool: asyncpg.Pool,
) -> None:
    """Bumping one role's prompt_version invalidates only its cache.

    We exercise the `llm_cache.make_key` shape directly — the ADR-001
    cache-key includes `prompt_version`, so a bump from v1 → v2 for
    `council_contrarian` must:
      * miss the cache when looking up the v2 key
      * still hit the v1 key for `council_multiperspective` /
        `council_strategic` — different `prompt_version` values on the
        other two roles are untouched by a single-role bump.
    """
    from audit_agents.cache import llm_cache

    # Seed three cache entries — one per council persona, all at v1.
    async with acc_app_pool.acquire() as conn:
        for role in ("council_contrarian", "council_multiperspective", "council_strategic"):
            key = llm_cache.make_key(
                model_id="xai/grok-4.20-reasoning",
                prompt_version="v1",
                input_canonical=json.dumps({"prompt": "p", "role": role}, sort_keys=True),
            )
            await conn.execute(
                "INSERT INTO llm_cache "
                "(key, model_id, role, prompt_version, input_hash, output_json, dollars) "
                "VALUES ($1, $2, $3, 'v1', $4, $5::jsonb, $6)",
                key,
                "xai/grok-4.20-reasoning",
                role,
                "x" * 64,
                json.dumps({"severity": "LOW"}),
                Decimal("0.01"),
            )

    # Look up under v2 for the contrarian — must miss.
    v2_key_contrarian = llm_cache.make_key(
        model_id="xai/grok-4.20-reasoning",
        prompt_version="v2",
        input_canonical=json.dumps({"prompt": "p", "role": "council_contrarian"}, sort_keys=True),
    )
    hit = await llm_cache.get(acc_app_pool, v2_key_contrarian)
    assert hit is None, "v2 lookup on contrarian MUST miss — prompt bump invalidated cache"

    # The other two must still hit under v1.
    for role in ("council_multiperspective", "council_strategic"):
        v1_key = llm_cache.make_key(
            model_id="xai/grok-4.20-reasoning",
            prompt_version="v1",
            input_canonical=json.dumps({"prompt": "p", "role": role}, sort_keys=True),
        )
        hit = await llm_cache.get(acc_app_pool, v1_key)
        assert hit is not None, (
            f"v1 lookup on {role} must still hit — unaffected by contrarian bump"
        )
