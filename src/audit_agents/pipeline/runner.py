"""End-to-end single-provider pipeline driver.

Five stages in fixed order:

    order_analyzer → ubo_researcher → dipres_xref → council → summarizer

After each stage:

1. UPSERT `pipeline_state (job_id, stage_name)` with the stage's JSONB
   output + dollar cost.
2. Sum `dollars_so_far`; if `>= cap_usd`, halt and persist a partial
   `audit_results` row with `aggregate_severity='UNDETERMINED'`,
   `note='cost cap exceeded at stage <name>'`, and flip
   `provider_jobs.status='cost_exceeded'`.
3. Before each stage: check if pipeline_state already has a row — if so,
   skip the stage and re-use the persisted output.

Cost-cap enforcement lives **only** here, never in any stage agent. An
AST scan in `tests/pipeline/test_cost_cap.py` pins this invariant.

The `run_agent` argument is a dependency-injection seam: tests pass a
deterministic mock; production wires `agents.Runner.run` + the
`llm_cache` wrapper.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel

from audit_agents import agents as agents_mod
from audit_agents.council.runner import PERSONAS, run_council
from audit_agents.obs import metrics as obs_metrics
from audit_agents.pipeline.accounting import stage_dollars
from audit_agents.queue.ops import heartbeat_lease
from audit_agents.schemas import (
    AuditResultRow,
    CouncilVerdict,
    OrderAnalysis,
    PipelineResult,
    ProviderJob,
    ProviderMeta,
    ProviderProfile,
    Severity,
    TransferReport,
    UboReport,
)

if TYPE_CHECKING:  # pragma: no cover — hint-only
    import asyncpg

# Canonical stage ordering. Tuple is load-bearing — the end-to-end
# test asserts exactly these five stage_name values in pipeline_state.
STAGE_ORDERS = "orders"
STAGE_UBO = "ubo"
STAGE_DIPRES = "dipres"
STAGE_COUNCIL = "council"
STAGE_SUMMARIZER = "summarizer"
STAGE_ORDER: tuple[str, ...] = (
    STAGE_ORDERS,
    STAGE_UBO,
    STAGE_DIPRES,
    STAGE_COUNCIL,
    STAGE_SUMMARIZER,
)


class RunAgentCallable(Protocol):
    async def __call__(self, agent: Any, prompt: str, **kwargs: Any) -> Any:  # pragma: no cover
        ...


class _Conn(Protocol):
    async def execute(self, sql: str, *args: Any) -> Any: ...  # pragma: no cover
    async def fetchrow(self, sql: str, *args: Any) -> Any: ...  # pragma: no cover
    async def fetchval(self, sql: str, *args: Any) -> Any: ...  # pragma: no cover


# ---------------------------------------------------------------------------
# UPSERT helpers.
# ---------------------------------------------------------------------------


_UPSERT_PIPELINE_STATE = """
INSERT INTO pipeline_state (job_id, stage_name, output_json, dollars)
VALUES ($1, $2, $3::jsonb, $4)
ON CONFLICT (job_id, stage_name) DO UPDATE
SET output_json = EXCLUDED.output_json,
    dollars     = EXCLUDED.dollars,
    completed_at = now();
"""

_SELECT_PIPELINE_STATE = """
SELECT output_json, dollars FROM pipeline_state
WHERE job_id = $1 AND stage_name = $2;
"""


async def _checkpoint_stage(
    conn: _Conn,
    *,
    job_id: int,
    stage_name: str,
    output: BaseModel | dict[str, Any],
    dollars: Decimal,
) -> None:
    """Single-row UPSERT."""
    payload = output.model_dump(mode="json") if isinstance(output, BaseModel) else output
    await conn.execute(
        _UPSERT_PIPELINE_STATE,
        job_id,
        stage_name,
        json.dumps(payload),
        dollars,
    )


async def _load_checkpoint(
    conn: _Conn, *, job_id: int, stage_name: str
) -> tuple[Any, Decimal] | None:
    """Return (output_json, dollars) if already persisted, else None."""
    row = await conn.fetchrow(_SELECT_PIPELINE_STATE, job_id, stage_name)
    if row is None:
        return None
    raw = row["output_json"]
    if isinstance(raw, str | bytes):
        raw = json.loads(raw)
    return raw, Decimal(str(row["dollars"]))


# ---------------------------------------------------------------------------
# Audit-results persistence.
# ---------------------------------------------------------------------------


_UPSERT_AUDIT_RESULTS = """
INSERT INTO audit_results (
    audit_run_id, supplier_rut, fiscal_year,
    aggregate_severity, profile_json, opinions, provider_profile,
    total_dollars, note
) VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7::jsonb, $8, $9)
ON CONFLICT (supplier_rut, fiscal_year, audit_run_id) DO UPDATE
SET aggregate_severity = EXCLUDED.aggregate_severity,
    profile_json       = EXCLUDED.profile_json,
    opinions           = EXCLUDED.opinions,
    provider_profile   = EXCLUDED.provider_profile,
    total_dollars      = EXCLUDED.total_dollars,
    note               = EXCLUDED.note,
    completed_at       = now();
"""


async def _persist_audit_results(
    conn: _Conn,
    *,
    job: ProviderJob,
    aggregate_severity: Severity,
    opinions_json: list[dict[str, Any]] | None,
    provider_profile: ProviderProfile | None,
    total_dollars: Decimal,
    note: str | None,
) -> AuditResultRow:
    """Write the final `audit_results` row via UPSERT."""
    profile_dump = (
        provider_profile.model_dump(mode="json") if provider_profile is not None else None
    )
    await conn.execute(
        _UPSERT_AUDIT_RESULTS,
        job.audit_run_id,
        job.supplier_rut,
        job.fiscal_year,
        aggregate_severity.value,
        json.dumps(profile_dump) if profile_dump is not None else None,
        json.dumps(opinions_json) if opinions_json is not None else None,
        json.dumps(profile_dump) if profile_dump is not None else None,
        total_dollars,
        note,
    )
    return AuditResultRow(
        audit_run_id=job.audit_run_id,
        supplier_rut=job.supplier_rut,
        fiscal_year=job.fiscal_year,
        aggregate_severity=aggregate_severity,
        total_dollars=total_dollars,
        note=note,
    )


async def _mark_provider_job_status(conn: _Conn, *, job_id: int, status: str) -> None:
    """Update provider_jobs.status if the row exists."""
    # Fire-and-forget — some tests pre-create the row; other callers may not.
    await conn.execute(
        "UPDATE provider_jobs SET status = $1 WHERE id = $2",
        status,
        job_id,
    )


# ---------------------------------------------------------------------------
# Stage drivers.
# ---------------------------------------------------------------------------


async def _run_stage_agent(
    *,
    run_agent: RunAgentCallable,
    agent: Any,
    prompt: str,
    context: Any = None,
) -> tuple[Any, Decimal]:
    """Single call into a stage agent; returns (final_output, dollars).

    `context` is the Toolbox — forwarded to `run_agent` as the
    `context=` kwarg so the underlying `Runner.run` threads it into
    `ctx.context` inside each `@function_tool`. Stages that don't have
    a toolbox (legacy mock-runner tests that dispatch by `agent.name`)
    omit it; the downstream runner already treats `context=None` as
    "dispatch without a context", matching the Agents SDK default.
    """
    if context is None:
        res = await run_agent(agent, prompt)
    else:
        res = await run_agent(agent, prompt, context=context)
    return res.final_output, stage_dollars(res)


def _orders_prompt(
    job: ProviderJob,
    *,
    items: list[Any] | None = None,
    truncated: bool = False,
    total_upstream: int | None = None,
) -> str:
    """Order-analyzer prompt with optional pre-fetched payload.

    When ``items`` is provided, the stage has pre-fetched through the
    connector and budgeted the payload under
    :data:`~audit_agents.pipeline.prompt_discipline.MAX_PROMPT_DATA_BYTES`.
    The embedded JSON envelope carries a ``_truncated`` flag the LLM
    uses to caveat its reasoning when analysis is based on a partial
    view.
    """
    base = (
        f"Analyse purchase orders for supplier_rut={job.supplier_rut} "
        f"in fiscal_year={job.fiscal_year}. Return OrderAnalysis JSON."
    )
    if items is None:
        return base
    envelope = {
        "items": [_as_jsonable(x) for x in items],
        "_truncated": bool(truncated),
        "total_upstream": int(total_upstream) if total_upstream is not None else len(items),
    }
    envelope_json = json.dumps(envelope, default=str)
    return (
        f"{base}\n\n"
        "Upstream data (pre-fetched and size-budgeted):\n"
        f"{envelope_json}\n\n"
        "If `_truncated: true`, note in your reasoning that the analysis "
        "is based on a partial view and recommend a second pass."
    )


def _ubo_prompt(
    job: ProviderJob,
    *,
    items: list[Any] | None = None,
    truncated: bool = False,
    total_upstream: int | None = None,
) -> str:
    base = f"Resolve UBO graph for supplier_rut={job.supplier_rut}. Return UboReport JSON."
    if items is None:
        return base
    envelope = {
        "items": [_as_jsonable(x) for x in items],
        "_truncated": bool(truncated),
        "total_upstream": int(total_upstream) if total_upstream is not None else len(items),
    }
    envelope_json = json.dumps(envelope, default=str)
    return (
        f"{base}\n\n"
        "Upstream data (pre-fetched and size-budgeted):\n"
        f"{envelope_json}\n\n"
        "If `_truncated: true`, note in your reasoning that the UBO view "
        "is partial and recommend widening the hop horizon on a second pass."
    )


def _dipres_prompt(
    job: ProviderJob,
    *,
    items: list[Any] | None = None,
    truncated: bool = False,
    total_upstream: int | None = None,
) -> str:
    base = (
        f"Cross-reference DIPRES transfers for supplier_rut={job.supplier_rut} "
        f"in fiscal_year={job.fiscal_year}. Return TransferReport JSON."
    )
    if items is None:
        return base
    envelope = {
        "items": [_as_jsonable(x) for x in items],
        "_truncated": bool(truncated),
        "total_upstream": int(total_upstream) if total_upstream is not None else len(items),
    }
    envelope_json = json.dumps(envelope, default=str)
    return (
        f"{base}\n\n"
        "Upstream data (pre-fetched and size-budgeted):\n"
        f"{envelope_json}\n\n"
        "If `_truncated: true`, note in your reasoning that the transfer "
        "cross-reference is partial and recommend a deeper cartera scan."
    )


def _as_jsonable(obj: Any) -> Any:
    """Convert a Pydantic model (or anything else) to a JSON-encodable form.

    Mirrors :func:`audit_agents.pipeline.prompt_discipline._json_default`
    without coupling the runner to its private helper. Stage prompts
    serialise envelopes via stdlib ``json.dumps`` with ``default=str``,
    but Pydantic instances need ``model_dump()`` first to avoid
    emitting `<Order ...>` repr strings.
    """
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    return obj


def _summarizer_prompt(verdict: CouncilVerdict, job: ProviderJob) -> str:
    return (
        "Combine the upstream stage outputs and the council verdict into a "
        "single ProviderProfile. Council aggregate severity was: "
        f"{verdict.aggregate_severity.value}. "
        f"The job-descriptor-bound fields you MUST preserve verbatim are: "
        f"supplier_rut={job.supplier_rut}, fiscal_year={job.fiscal_year}. "
        "Do NOT invent supplier names, owner names, RUTs, or transfer "
        "amounts that are not present in an upstream stage output."
    )


def _summarizer_schema_corrective_prompt(
    *,
    job: ProviderJob,
    wrong_supplier_rut: str,
    wrong_fiscal_year: int,
) -> str:
    """Fix 3 corrective prompt — sent when the LLM drifted on structured fields."""
    return (
        f"Your previous reply set supplier_rut={wrong_supplier_rut!r} and "
        f"fiscal_year={wrong_fiscal_year}, but these MUST be exactly "
        f"supplier_rut={job.supplier_rut!r} and fiscal_year={job.fiscal_year}. "
        "Regenerate the ProviderProfile preserving the narrative content "
        "but fixing these two structured fields. No other changes."
    )


def _summarizer_whitelist_corrective_prompt(
    *,
    extraneous: set[str],
    whitelist: set[str],
) -> str:
    """Fix 4 corrective prompt — sent when the narrative cites phantom RUTs."""
    extraneous_list = ", ".join(sorted(extraneous))
    whitelist_list = ", ".join(sorted(whitelist)) if whitelist else "(none)"
    return (
        f"Your narrative referenced the following RUTs which are NOT present "
        f"in any upstream stage output: {extraneous_list}. "
        f"Only the following RUTs may appear in the narrative: {whitelist_list}. "
        "Regenerate the ProviderProfile citing ONLY these whitelisted RUTs. "
        "Preserve the analytical content and severity verdict; strip any "
        "invented supplier names, owner names, or transfer amounts that "
        "reference the phantom RUTs."
    )


_REDACTED_NARRATIVE_TEMPLATE = (
    "[REDACTED: el summarizer produjo RUTs extraños ({extraneous}) que no "
    "aparecen en las etapas aguas arriba. Ver los campos estructurados "
    "(supplier_rut, aggregate_severity) y las referencias de evidencia "
    "para el estado fundamental del caso.]"
)


def _summarizer_fidelity_corrective_prompt(
    *,
    violations: list[tuple[str, str]],
    hard_facts_block: str,
    base_prompt: str,
) -> str:
    """Corrective prompt for the narrative-fidelity retry.

    Lists the violating phrases + reasons (first 5, to bound prompt
    size), re-asserts the HARD FACTS block verbatim, then defers to the
    original instruction. The LLM is asked to regenerate the
    ProviderProfile without the prohibited claims.
    """
    bullets = "\n".join(f"- '{phrase}' — {reason}" for phrase, reason in violations[:5])
    return (
        "Tu narrativa contiene claims sin respaldo en los upstream facts:\n"
        f"{bullets}\n\n"
        "Regenera el narrative sin estos claims. Cita solo los hechos en "
        "el bloque HARD FACTS.\n\n"
        f"{hard_facts_block}\n\n"
        f"{base_prompt}"
    )


# ---------------------------------------------------------------------------
# Main entrypoint.
# ---------------------------------------------------------------------------


async def run_provider_pipeline(
    toolbox: Any,
    job: ProviderJob,
    *,
    cap_usd: Decimal,
    db: _Conn,
    run_agent: RunAgentCallable,
    parse_error_types: tuple[type[BaseException], ...] = (Exception,),
    heartbeat_pool: asyncpg.Pool | None = None,
    heartbeat_tick_seconds: float = 60.0,
    heartbeat_lease_seconds: int = 900,
) -> PipelineResult:
    """Drive the five-stage pipeline for one provider.

    See module docstring for the invariants. `toolbox` is unused when the
    mock Runner dispatches by `agent.name`; the
    agent factories themselves accept `None` because they `del tb` inside.

    When `heartbeat_pool` is set, an asyncio task
    renews `provider_jobs.lease_expires_at` every `heartbeat_tick_seconds`
    (default 60s in production). The default lease window is 15 minutes
    (900s); the tick-to-lease ratio gives slack before a missed tick allows
    another worker to steal the job.

    The heartbeat task swallows all exceptions — a transient DB glitch
    must NOT break the pipeline. If the job has moved out of `running`
    (caller cancelled, completed in parallel), the UPDATE is bounded by
    `status = 'running'` so it becomes a silent no-op.
    """

    # -----------------------------------------------------------------
    # Heartbeat lifecycle.
    # -----------------------------------------------------------------
    hb_task = await _start_heartbeat_task(
        pool=heartbeat_pool,
        job_id=job.job_id,
        tick_seconds=heartbeat_tick_seconds,
        lease_seconds=heartbeat_lease_seconds,
    )
    # Observe pipeline wall-clock duration.
    start_ts = time.monotonic()
    try:
        return await _run_pipeline_body(
            toolbox=toolbox,
            job=job,
            cap_usd=cap_usd,
            db=db,
            run_agent=run_agent,
            parse_error_types=parse_error_types,
        )
    finally:
        with contextlib.suppress(Exception):
            obs_metrics.observe_pipeline_duration(time.monotonic() - start_ts)
        await _stop_heartbeat_task(hb_task)


async def _start_heartbeat_task(
    *,
    pool: asyncpg.Pool | None,
    job_id: int,
    tick_seconds: float,
    lease_seconds: int,
) -> asyncio.Task[None] | None:
    if pool is None:
        return None

    async def _hb_loop() -> None:
        # Sleep-then-heartbeat: a fresh dequeue already set the lease, so
        # the first tick is not required instantly. On cancel the sleep
        # raises CancelledError and the loop exits cleanly.
        while True:
            try:
                await asyncio.sleep(tick_seconds)
            except asyncio.CancelledError:
                raise
            # Heartbeat errors must NOT break the pipeline. A transient DB
            # blip is silently swallowed;
            # the row's status='running' predicate inside heartbeat_lease
            # also absorbs the case where the job moved to done under us.
            with contextlib.suppress(Exception):
                await heartbeat_lease(pool, job_id, lease_seconds=lease_seconds)

    task = asyncio.create_task(_hb_loop(), name=f"heartbeat-job-{job_id}")
    return task


async def _stop_heartbeat_task(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


async def _run_pipeline_body(
    *,
    toolbox: Any,
    job: ProviderJob,
    cap_usd: Decimal,
    db: _Conn,
    run_agent: RunAgentCallable,
    parse_error_types: tuple[type[BaseException], ...],
) -> PipelineResult:
    """Actual 5-stage body — extracted so the heartbeat wrapping stays tidy."""

    stages_completed: list[str] = []
    total_dollars = Decimal("0")

    # -----------------------------------------------------------------
    # Stage 1 — order_analyzer.
    # -----------------------------------------------------------------
    orders = await _stage_orders(
        db=db,
        job=job,
        toolbox=toolbox,
        run_agent=run_agent,
        dollars_accumulator=lambda d: None,
    )
    orders_out, orders_dollars = orders
    total_dollars += orders_dollars
    stages_completed.append(STAGE_ORDERS)

    if total_dollars >= cap_usd:
        return await _halt_cost_cap(
            db=db,
            job=job,
            stage=STAGE_ORDERS,
            cap_usd=cap_usd,
            total_dollars=total_dollars,
            stages_completed=stages_completed,
        )

    # -----------------------------------------------------------------
    # Stage 2 — ubo_researcher.
    # -----------------------------------------------------------------
    ubo_out, ubo_dollars = await _stage_ubo(db=db, job=job, toolbox=toolbox, run_agent=run_agent)
    total_dollars += ubo_dollars
    stages_completed.append(STAGE_UBO)
    if total_dollars >= cap_usd:
        return await _halt_cost_cap(
            db=db,
            job=job,
            stage=STAGE_UBO,
            cap_usd=cap_usd,
            total_dollars=total_dollars,
            stages_completed=stages_completed,
        )

    # -----------------------------------------------------------------
    # Stage 3 — dipres_xref.
    # -----------------------------------------------------------------
    dipres_out, dipres_dollars = await _stage_dipres(
        db=db, job=job, toolbox=toolbox, run_agent=run_agent
    )
    total_dollars += dipres_dollars
    stages_completed.append(STAGE_DIPRES)
    if total_dollars >= cap_usd:
        return await _halt_cost_cap(
            db=db,
            job=job,
            stage=STAGE_DIPRES,
            cap_usd=cap_usd,
            total_dollars=total_dollars,
            stages_completed=stages_completed,
        )

    # -----------------------------------------------------------------
    # Stage 4 — council.
    # -----------------------------------------------------------------
    verdict, council_dollars = await _stage_council(
        db=db,
        job=job,
        toolbox=toolbox,
        run_agent=run_agent,
        orders=orders_out,
        ubo=ubo_out,
        transfers=dipres_out,
        parse_error_types=parse_error_types,
    )
    total_dollars += council_dollars
    stages_completed.append(STAGE_COUNCIL)
    if total_dollars >= cap_usd:
        return await _halt_cost_cap(
            db=db,
            job=job,
            stage=STAGE_COUNCIL,
            cap_usd=cap_usd,
            total_dollars=total_dollars,
            stages_completed=stages_completed,
        )

    # -----------------------------------------------------------------
    # Stage 5 — summarizer.
    # -----------------------------------------------------------------
    profile, summarizer_dollars = await _stage_summarizer(
        db=db,
        job=job,
        toolbox=toolbox,
        run_agent=run_agent,
        verdict=verdict,
        orders=orders_out,
        ubo=ubo_out,
        transfers=dipres_out,
    )
    total_dollars += summarizer_dollars
    stages_completed.append(STAGE_SUMMARIZER)
    if total_dollars >= cap_usd:
        return await _halt_cost_cap(
            db=db,
            job=job,
            stage=STAGE_SUMMARIZER,
            cap_usd=cap_usd,
            total_dollars=total_dollars,
            stages_completed=stages_completed,
        )

    # -----------------------------------------------------------------
    # Persist audit_results and return.
    # -----------------------------------------------------------------
    opinions_json = [o.model_dump(mode="json") for o in verdict.opinions]
    audit_row = await _persist_audit_results(
        db,
        job=job,
        aggregate_severity=verdict.aggregate_severity,
        opinions_json=opinions_json,
        provider_profile=profile,
        total_dollars=total_dollars,
        note=None,
    )
    await _mark_provider_job_status(db, job_id=job.job_id, status="done")
    return PipelineResult(
        audit_result=audit_row,
        stages_completed=stages_completed,
        total_dollars=total_dollars,
        halted_at_stage=None,
    )


# ---------------------------------------------------------------------------
# Stage bodies — each one checks for an existing checkpoint first.
# ---------------------------------------------------------------------------


async def _stage_orders(
    *,
    db: _Conn,
    job: ProviderJob,
    toolbox: Any,
    run_agent: RunAgentCallable,
    dollars_accumulator: Any,  # reserved for future meter tap
) -> tuple[OrderAnalysis, Decimal]:
    del dollars_accumulator
    existing = await _load_checkpoint(db, job_id=job.job_id, stage_name=STAGE_ORDERS)
    if existing is not None:
        data, dollars = existing
        return OrderAnalysis.model_validate(data), dollars
    agent = agents_mod.order_analyzer(toolbox)
    prompt = await _build_orders_prompt(job=job, toolbox=toolbox)
    _started = time.monotonic()
    out, dollars = await _run_stage_agent(
        run_agent=run_agent, agent=agent, prompt=prompt, context=toolbox
    )
    with contextlib.suppress(Exception):
        obs_metrics.observe_stage_duration(STAGE_ORDERS, time.monotonic() - _started)
    orders: OrderAnalysis = out
    await _checkpoint_stage(
        db, job_id=job.job_id, stage_name=STAGE_ORDERS, output=orders, dollars=dollars
    )
    return orders, dollars


async def _build_orders_prompt(*, job: ProviderJob, toolbox: Any) -> str:
    """Pre-fetch orders, budget them, and format the prompt envelope.

    Dispatch order:

    1. ``toolbox.facade``: when the mode-aware facade is wired,
       route through it so real-mode runs call
       ``ChilecompraRepo.get_provider_orders_real`` via the
       ``resolve_supplier_code`` bridge on ``MinistriesRepo``. Fixture
       mode still lands on ``ChilecompraRepo.get_provider_orders``.
    2. ``toolbox.chilecompra``: end-to-end tests that mock
       the Runner and only attach a ``chilecompra`` connector without a
       facade keep working via the original path. This is the
       backward-compat rail the tests ride on.
    3. No usable toolbox: return the legacy data-less prompt and let the
       LLM's tool-call path do the work. A real outage will surface
       inside the Runner via the tool ``failure_error`` channel.

    Regardless of the dispatch path, the payload is piped through
    :func:`~audit_agents.pipeline.prompt_discipline.truncate_to_budget`
    before landing in the prompt — the guard that keeps a
    Salud-y-Vida-style (10k+ OCs) provider from blowing past Grok's
    context window.
    """
    raw: list[Any] | None = None
    if toolbox is not None and getattr(toolbox, "facade", None) is not None:
        try:
            raw = list(
                await toolbox.facade.get_provider_orders(
                    job.supplier_rut,
                    fiscal_year=job.fiscal_year,
                    suspicious_only=True,
                )
            )
        except Exception:
            raw = None
    if raw is None and toolbox is not None and hasattr(toolbox, "chilecompra"):
        try:
            raw = list(
                await toolbox.chilecompra.get_provider_orders(
                    supplier_rut=job.supplier_rut,
                    year=job.fiscal_year,
                )
            )
        except Exception:
            raw = None
    if raw is None:
        return _orders_prompt(job)

    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    fit, truncated = truncate_to_budget(raw)
    return _orders_prompt(job, items=fit, truncated=truncated, total_upstream=len(raw))


async def _stage_ubo(
    *,
    db: _Conn,
    job: ProviderJob,
    toolbox: Any,
    run_agent: RunAgentCallable,
) -> tuple[UboReport, Decimal]:
    existing = await _load_checkpoint(db, job_id=job.job_id, stage_name=STAGE_UBO)
    if existing is not None:
        data, dollars = existing
        return UboReport.model_validate(data), dollars
    agent = agents_mod.ubo_researcher(toolbox)
    prompt = await _build_ubo_prompt(job=job, toolbox=toolbox)
    _started = time.monotonic()
    out, dollars = await _run_stage_agent(
        run_agent=run_agent, agent=agent, prompt=prompt, context=toolbox
    )
    with contextlib.suppress(Exception):
        obs_metrics.observe_stage_duration(STAGE_UBO, time.monotonic() - _started)
    ubo: UboReport = out
    await _checkpoint_stage(
        db, job_id=job.job_id, stage_name=STAGE_UBO, output=ubo, dollars=dollars
    )
    return ubo, dollars


async def _build_ubo_prompt(*, job: ProviderJob, toolbox: Any) -> str:
    """Pre-fetch UBO ownership paths, budget them, and format the envelope.

    Dispatch mirrors ``_build_orders_prompt``: prefer ``toolbox.facade``
    so real mode reads ``ministries.ubo_paths_real``; fall back to
    ``toolbox.ministries.ubo_paths_lookup`` when no facade is wired.

    ``ubo_paths_lookup`` can explode for holding companies with dense
    cross-ownership graphs — the budget guard caps the prompt even
    when the underlying MinistriesRepo returns thousands of rows.
    """
    raw: list[Any] | None = None
    if toolbox is not None and getattr(toolbox, "facade", None) is not None:
        try:
            raw = list(await toolbox.facade.ubo_paths(job.supplier_rut))
        except Exception:
            raw = None
    if raw is None and toolbox is not None and hasattr(toolbox, "ministries"):
        try:
            raw = list(await toolbox.ministries.ubo_paths_lookup(rut=job.supplier_rut))
        except Exception:
            raw = None
    if raw is None:
        return _ubo_prompt(job)

    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    fit, truncated = truncate_to_budget(raw)
    return _ubo_prompt(job, items=fit, truncated=truncated, total_upstream=len(raw))


async def _stage_dipres(
    *,
    db: _Conn,
    job: ProviderJob,
    toolbox: Any,
    run_agent: RunAgentCallable,
) -> tuple[TransferReport, Decimal]:
    existing = await _load_checkpoint(db, job_id=job.job_id, stage_name=STAGE_DIPRES)
    if existing is not None:
        data, dollars = existing
        return TransferReport.model_validate(data), dollars
    agent = agents_mod.dipres_xref(toolbox)
    prompt = await _build_dipres_prompt(job=job, toolbox=toolbox)
    _started = time.monotonic()
    out, dollars = await _run_stage_agent(
        run_agent=run_agent, agent=agent, prompt=prompt, context=toolbox
    )
    with contextlib.suppress(Exception):
        obs_metrics.observe_stage_duration(STAGE_DIPRES, time.monotonic() - _started)
    transfers: TransferReport = out
    await _checkpoint_stage(
        db,
        job_id=job.job_id,
        stage_name=STAGE_DIPRES,
        output=transfers,
        dollars=dollars,
    )
    return transfers, dollars


async def _build_dipres_prompt(*, job: ProviderJob, toolbox: Any) -> str:
    """Pre-fetch DIPRES transfers, budget them, and format the envelope.

    Dispatch mirrors ``_build_orders_prompt``: prefer ``toolbox.facade``
    so real mode reads ``audit_2026.fact_og1_transfers`` via
    ``DipresRepo.get_transfers_by_counterpart_real``; fall back to the
    fixture ``get_transfers_by_counterpart`` when no facade is wired.

    DIPRES cartera has ~2M transfer rows; a top-counterpart slice can
    span years for chronic contractors. The guard keeps the prompt
    bounded even when the upstream view returns thousands of rows.
    """
    raw: list[Any] | None = None
    if toolbox is not None and getattr(toolbox, "facade", None) is not None:
        try:
            raw = list(
                await toolbox.facade.transfers_by_counterpart(
                    job.supplier_rut,
                    fiscal_year=job.fiscal_year,
                )
            )
        except Exception:
            raw = None
    if raw is None and toolbox is not None and hasattr(toolbox, "dipres"):
        try:
            raw = list(
                await toolbox.dipres.get_transfers_by_counterpart(
                    rut=job.supplier_rut,
                    year=job.fiscal_year,
                )
            )
        except Exception:
            raw = None
    if raw is None:
        return _dipres_prompt(job)

    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    fit, truncated = truncate_to_budget(raw)
    return _dipres_prompt(job, items=fit, truncated=truncated, total_upstream=len(raw))


async def _stage_council(
    *,
    db: _Conn,
    job: ProviderJob,
    toolbox: Any,
    run_agent: RunAgentCallable,
    orders: OrderAnalysis,
    ubo: UboReport,
    transfers: TransferReport,
    parse_error_types: tuple[type[BaseException], ...],
) -> tuple[CouncilVerdict, Decimal]:
    existing = await _load_checkpoint(db, job_id=job.job_id, stage_name=STAGE_COUNCIL)
    if existing is not None:
        data, dollars = existing
        return CouncilVerdict.model_validate(data), dollars

    personas = {
        "contrarian": agents_mod.council_contrarian(toolbox),
        "multiperspective": agents_mod.council_multiperspective(toolbox),
        "strategic": agents_mod.council_strategic(toolbox),
    }

    # Wrap `run_agent` to tap per-call dollar costs into a shared accumulator.
    call_dollars = Decimal("0")

    class _DollarTappingRunner:
        async def __call__(self, agent: Any, prompt: str, **kwargs: Any) -> Any:
            nonlocal call_dollars
            res = await run_agent(agent, prompt, **kwargs)
            call_dollars += stage_dollars(res)
            return res

    provider_meta = ProviderMeta(
        supplier_rut=job.supplier_rut,
        supplier_name=job.supplier_rut,  # We don't carry supplier_name yet.
        fiscal_year=job.fiscal_year,
        total_spend_clp=0,
    )
    _started = time.monotonic()
    verdict = await run_council(
        provider_meta=provider_meta,
        orders=orders,
        ubo=ubo,
        transfers=transfers,
        personas=personas,
        run_agent=_DollarTappingRunner(),
        parse_error_types=parse_error_types,
        resolved_model=_ensure(personas["contrarian"].model),
    )
    with contextlib.suppress(Exception):
        obs_metrics.observe_stage_duration(STAGE_COUNCIL, time.monotonic() - _started)
    # Final safety: we must always have exactly 6 opinions (3 personas x 2
    # rounds). The UNDETERMINED path still emits a CouncilOpinion per slot.
    assert len(verdict.opinions) == 6, (
        f"Council produced {len(verdict.opinions)} opinions; expected 6"
    )
    # Only the 3 canonical personas.
    assert {o.personality for o in verdict.opinions} == set(PERSONAS)

    await _checkpoint_stage(
        db,
        job_id=job.job_id,
        stage_name=STAGE_COUNCIL,
        output=verdict,
        dollars=call_dollars,
    )
    return verdict, call_dollars


async def _stage_summarizer(
    *,
    db: _Conn,
    job: ProviderJob,
    toolbox: Any,
    run_agent: RunAgentCallable,
    verdict: CouncilVerdict,
    orders: OrderAnalysis,
    ubo: UboReport,
    transfers: TransferReport,
) -> tuple[ProviderProfile, Decimal]:
    """Summarizer stage with anti-hallucination guardrails.

    Structured-field validation (Fix 3):
      1. First attempt runs the summarizer agent with the concrete
         job_id bound into its prompt examples (Fix 1).
      2. If the returned ProviderProfile's `supplier_rut` or
         `fiscal_year` do NOT match the job descriptor, issue a single
         corrective retry with a prompt that quotes both the wrong
         and the correct values.
      3. After the retry, force-overwrite the two fields via
         `model_copy(update=...)` so the structured record is
         guaranteed correct even if the LLM stubbornly drifted twice.

    Narrative RUT whitelist (Fix 4):
      4. Build the whitelist of RUTs legitimately cited upstream
         (job supplier, UBO owners / family conflicts, DIPRES
         counterparts, council-reasoning citations).
      5. Extract RUTs from the narrative; any extraneous ones trigger
         a single corrective retry with a prompt listing the phantoms
         and the full whitelist.
      6. If the retry's narrative STILL contains extraneous RUTs,
         replace the narrative with a placeholder that points the
         auditor at the structured fields; severity verdict is
         preserved (council aggregate wins unconditionally).

    Retry budget: max 2 extra LLM calls per summarizer invocation
    worst-case (1 schema retry + 1 whitelist retry). All retries run
    at temp=0. The summarizer is not an aggregation stage.
    """
    from audit_agents.pipeline.narrative_fidelity import (
        build_hard_facts_block,
        build_structured_fallback,
        extract_facts,
        find_fidelity_violations,
    )
    from audit_agents.pipeline.summarizer_validation import (
        build_rut_whitelist,
        find_extraneous_ruts,
    )

    existing = await _load_checkpoint(db, job_id=job.job_id, stage_name=STAGE_SUMMARIZER)
    if existing is not None:
        data, dollars = existing
        return ProviderProfile.model_validate(data), dollars

    # Narrative-fidelity prep — extract upstream facts + render the
    # HARD FACTS block so the first prompt already anchors the LLM on ground
    # truth. Sibling layer to the RUT whitelist and safety envelope.
    facts = extract_facts(orders, ubo, transfers, verdict)
    hard_facts = build_hard_facts_block(facts)
    base_prompt = _summarizer_prompt(verdict, job)
    initial_prompt = f"{hard_facts}\n\n{base_prompt}"

    # Fix 1 — bind the concrete job_id into the prompt examples so the
    # LLM stops copying `job=42` verbatim into every EvidenceRef.locator.
    agent = agents_mod.summarizer(toolbox, job_id=job.job_id)
    _started = time.monotonic()
    out, dollars = await _run_stage_agent(
        run_agent=run_agent,
        agent=agent,
        prompt=initial_prompt,
        context=toolbox,
    )
    profile: ProviderProfile = out
    total_dollars = dollars

    # ------------------------------------------------------------------
    # Fix 3 — schema-field validation + corrective retry (bounded: 1).
    # ------------------------------------------------------------------
    if profile.supplier_rut != job.supplier_rut or profile.fiscal_year != job.fiscal_year:
        corrective = _summarizer_schema_corrective_prompt(
            job=job,
            wrong_supplier_rut=profile.supplier_rut,
            wrong_fiscal_year=profile.fiscal_year,
        )
        retry_out, retry_dollars = await _run_stage_agent(
            run_agent=run_agent,
            agent=agent,
            prompt=corrective,
            context=toolbox,
        )
        profile = retry_out
        total_dollars += retry_dollars
    # Defensive force-overwrite — guarantees correctness even if the
    # retry also drifted (or we never fired a retry but the LLM lied
    # in a subtly different way).
    profile = profile.model_copy(
        update={
            "supplier_rut": job.supplier_rut,
            "fiscal_year": job.fiscal_year,
        }
    )

    # ------------------------------------------------------------------
    # Fix 4 — narrative RUT whitelist + corrective retry (bounded: 1).
    # ------------------------------------------------------------------
    whitelist = build_rut_whitelist(
        job_supplier_rut=job.supplier_rut,
        orders=orders,
        ubo=ubo,
        transfers=transfers,
        verdict=verdict,
    )
    extraneous = find_extraneous_ruts(profile.narrative, whitelist)
    if extraneous:
        corrective_rut = _summarizer_whitelist_corrective_prompt(
            extraneous=extraneous,
            whitelist=whitelist,
        )
        retry_out, retry_dollars = await _run_stage_agent(
            run_agent=run_agent,
            agent=agent,
            prompt=corrective_rut,
            context=toolbox,
        )
        profile = retry_out
        total_dollars += retry_dollars
        # Re-apply schema-field force-overwrite after the whitelist retry
        # (the LLM may have drifted again on supplier_rut / fiscal_year).
        profile = profile.model_copy(
            update={
                "supplier_rut": job.supplier_rut,
                "fiscal_year": job.fiscal_year,
            }
        )
        # If the retry's narrative STILL has phantoms, redact it.
        still_extraneous = find_extraneous_ruts(profile.narrative, whitelist)
        if still_extraneous:
            redacted = _REDACTED_NARRATIVE_TEMPLATE.format(
                extraneous=", ".join(sorted(still_extraneous))
            )
            profile = profile.model_copy(update={"narrative": redacted})

    # ------------------------------------------------------------------
    # Narrative-fidelity layer. Composes AFTER the RUT whitelist (so any
    # RUT-redacted narrative still gets fact-checked) and BEFORE the safety
    # envelope (so the marker always wraps the final prose).
    #
    # Budget: max 1 fidelity retry. On persistent violations, replace
    # the narrative with the deterministic structured fallback.
    # ------------------------------------------------------------------
    violations = find_fidelity_violations(profile.narrative, facts)
    if violations:
        corrective_fidelity = _summarizer_fidelity_corrective_prompt(
            violations=violations,
            hard_facts_block=hard_facts,
            base_prompt=base_prompt,
        )
        retry_out, retry_dollars = await _run_stage_agent(
            run_agent=run_agent,
            agent=agent,
            prompt=corrective_fidelity,
            context=toolbox,
        )
        profile = retry_out
        total_dollars += retry_dollars
        # Re-apply schema-field force-overwrite after the fidelity retry
        # (the LLM may have drifted again on supplier_rut / fiscal_year).
        profile = profile.model_copy(
            update={
                "supplier_rut": job.supplier_rut,
                "fiscal_year": job.fiscal_year,
            }
        )
        # Re-check after retry.
        violations = find_fidelity_violations(profile.narrative, facts)
        if violations:
            fallback_narrative = build_structured_fallback(
                facts,
                supplier_rut=job.supplier_rut,
                fiscal_year=job.fiscal_year,
            )
            profile = profile.model_copy(update={"narrative": fallback_narrative})
            # Metric — lazy import matches the pattern used in safety.py.
            try:
                from audit_agents.obs import metrics as _obs_metrics

                _obs_metrics.increment_narrative_fallback()
            except Exception:  # pragma: no cover - defensive
                pass

    with contextlib.suppress(Exception):
        obs_metrics.observe_stage_duration(STAGE_SUMMARIZER, time.monotonic() - _started)

    # Honour council aggregate if the summarizer output drifted (defensive).
    profile = profile.model_copy(update={"aggregate_severity": verdict.aggregate_severity})

    # Safety envelope: AI-draft marker + refused-output mode. Applied AFTER
    # all anti-hallucination validation (schema retry, RUT
    # whitelist, redaction, fidelity retry + fallback) and AFTER the
    # council aggregate force-write, but BEFORE the checkpoint UPSERT —
    # so the persisted `output_json` (which is also what the auditor read
    # API returns) carries the marker.
    from audit_agents.pipeline.safety import apply_safety_envelope

    profile = apply_safety_envelope(profile, verdict)

    await _checkpoint_stage(
        db,
        job_id=job.job_id,
        stage_name=STAGE_SUMMARIZER,
        output=profile,
        dollars=total_dollars,
    )
    return profile, total_dollars


# ---------------------------------------------------------------------------
# Cost-cap halt path.
# ---------------------------------------------------------------------------


async def _halt_cost_cap(
    *,
    db: _Conn,
    job: ProviderJob,
    stage: str,
    cap_usd: Decimal,
    total_dollars: Decimal,
    stages_completed: list[str],
) -> PipelineResult:
    note = f"cost cap ${cap_usd} exceeded at stage {stage}"
    audit_row = await _persist_audit_results(
        db,
        job=job,
        aggregate_severity=Severity.UNDETERMINED,
        opinions_json=None,
        provider_profile=None,
        total_dollars=total_dollars,
        note=note,
    )
    await _mark_provider_job_status(db, job_id=job.job_id, status="cost_exceeded")
    return PipelineResult(
        audit_result=audit_row,
        stages_completed=stages_completed,
        total_dollars=total_dollars,
        halted_at_stage=stage,
    )


def _ensure(val: Any) -> str:
    """Coerce `agent.model` (a `LitellmModel` or a stub) to a printable id."""
    if hasattr(val, "model"):
        inner = val.model
        if isinstance(inner, str):
            return inner
    return str(val)


__all__ = [
    "STAGE_COUNCIL",
    "STAGE_DIPRES",
    "STAGE_ORDER",
    "STAGE_ORDERS",
    "STAGE_SUMMARIZER",
    "STAGE_UBO",
    "run_provider_pipeline",
]
