"""Operator + auditor CLI.

Five subcommands, wired via `click`:

    audit-agents start    [--workers N] [--audit-run-id UUID]
    audit-agents enqueue  --year Y --top N [--audit-run-id UUID]
    audit-agents status
    audit-agents replay   --job-id <id> [--audit-run-id UUID]
    audit-agents results  --severity S --year Y [--format md|json]

`start` runs `pipeline.pool.run_pool` until SIGTERM. For tests and smoke
runs we expose three patch-points so a CliRunner can swap the real
collaborators:

    _build_run_agent()                 -> Runner.run-compatible callable
    _stop_when_drained(pool, stop_ev)  -> coroutine that flips the
                                           supervisor's stop_event once
                                           the queue is empty; tests
                                           monkeypatch this for bounded
                                           runs
    _install_signal_handlers_in_pool() -> bool; tests return False so the
                                           pytest signal handlers aren't
                                           trampled

`results` is the auditor read API — it emits Markdown by default with raw
RUTs and inlined `EvidenceRef` locators resolved via `lineage.resolve`. JSON
mode is a raw dump for programmatic consumers.

Cost-cap enforcement lives in the pipeline driver, not here. RUTs are NEVER
masked. KeyboardInterrupt exits 130 per POSIX convention.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import uuid
from collections.abc import Coroutine
from decimal import Decimal
from typing import Any

import asyncpg
import click

log = logging.getLogger(__name__)


def _cli_async_timeout_seconds() -> int:
    """Resolve the CLI's async-thread-join timeout.

    We re-read this per-call (rather than cache) so a test that sets
    `AUDIT_AGENTS_CLI_ASYNC_TIMEOUT_SECONDS=1` to exercise the timeout
    branch sees the override immediately. Production invocations pay
    one extra env lookup per CLI run, which is negligible.

    Resolution order:
      1. `AUDIT_AGENTS_CLI_ASYNC_TIMEOUT_SECONDS` env var (explicit override).
      2. `Settings().cli_async_timeout_seconds` (default 3600).
      3. Hard fallback `3600` if Settings fails to construct (e.g. missing
         required env). The CLI then still enforces a ceiling.
    """
    raw = os.environ.get("AUDIT_AGENTS_CLI_ASYNC_TIMEOUT_SECONDS")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    try:
        from audit_agents.config import Settings

        return int(Settings().cli_async_timeout_seconds)  # type: ignore[call-arg]
    except Exception:
        return 3600


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run `coro` to completion regardless of whether a loop is active.

    Production invocations (operator runs `audit-agents ...`) hit the no-loop
    path and `asyncio.run` handles it. CliRunner-from-async-tests hits the
    nested-loop path, where we spin up a background thread with its own
    event loop so the outer pytest loop is undisturbed. This isolation is
    load-bearing for async pytest fixtures that drive the CLI from inside an
    active event loop.

    The nested-loop `Thread.join()` has a timeout so a background coroutine
    that never completes cannot strand the CLI forever. The thread is daemon
    so it dies with the process.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # No running loop — happy path.
        return asyncio.run(coro)

    # A loop is already running (typical from async-test CliRunner). Run
    # the coroutine on a dedicated thread with its own fresh loop so we
    # don't fight the caller's scheduler.
    result_holder: dict[str, Any] = {}

    def _thread_target() -> None:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            result_holder["value"] = loop.run_until_complete(coro)
        except BaseException as exc:  # relay across thread boundaries
            result_holder["error"] = exc
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    t = threading.Thread(target=_thread_target, daemon=True)
    t.start()
    timeout_s = _cli_async_timeout_seconds()
    t.join(timeout=timeout_s)
    if t.is_alive():
        # Background thread still running after the wall-clock ceiling.
        # Daemon=True so it dies with the process; we surface a clean
        # ClickException so the operator gets a non-zero exit instead of
        # a hang. The lingering coroutine is abandoned to its fate; the
        # process exit will close its DB connections (OS-level).
        raise click.ClickException(
            f"CLI async operation exceeded cli_async_timeout_seconds={timeout_s}; "
            f"aborting (background thread orphaned to process exit)"
        )
    if "error" in result_holder:
        raise result_holder["error"]
    return result_holder["value"]  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# DSN resolution.
# ---------------------------------------------------------------------------
#
# The app DB holds provider_jobs, pipeline_state, audit_results, and related
# tables. Operators can override via `AUDIT_AGENTS_APP_DSN`; otherwise we fall
# back to `CHILECOMPRA_DSN` for local development.


def _app_dsn() -> str:
    override = os.environ.get("AUDIT_AGENTS_APP_DSN")
    if override:
        return override
    chilecompra = os.environ.get("CHILECOMPRA_DSN")
    if not chilecompra:
        raise click.ClickException(
            "neither AUDIT_AGENTS_APP_DSN nor CHILECOMPRA_DSN is set; "
            "populate .env per .env.example before invoking the CLI"
        )
    return chilecompra


def _reader_dsn() -> str:
    """Resolve the SELECT-only DSN for the `results` read path.

    Resolution order:
      1. `AUDIT_AGENTS_READER_DSN` — the canonical env var; production
         deployments set this to a DSN authenticated as `audit_reader`.
         A bug in `results_cmd` that attempts to INSERT/UPDATE against
         `audit_results` then fails fast at the DB layer instead of silently
         mutating state.
      2. `AUDIT_AGENTS_APP_DSN` — the writable fallback. Preserves the
         pre-fix behaviour so a local dev without the reader role
         configured still gets a working `results` command.
      3. `CHILECOMPRA_DSN` — ultimate fallback, mirrors `_app_dsn`.
    """
    override = os.environ.get("AUDIT_AGENTS_READER_DSN")
    if override:
        return override
    # Fall back to the writable DSN so dev-loop ergonomics stay intact.
    return _app_dsn()


def _chilecompra_dsn() -> str:
    dsn = os.environ.get("CHILECOMPRA_DSN")
    if not dsn:
        raise click.ClickException("CHILECOMPRA_DSN not set; populate .env")
    return dsn


# ---------------------------------------------------------------------------
# Mode resolution (--mode CLI flag > AUDIT_AGENTS_MODE env > default).
# ---------------------------------------------------------------------------


def _resolve_mode(flag_value: str | None) -> str:
    """Return the effective mode, honouring the three-level precedence.

    1. Explicit ``--mode`` CLI flag (``flag_value`` when set).
    2. ``AUDIT_AGENTS_MODE`` env var (read into Settings).
    3. Default ``fixture`` (Settings default).

    Raises ``ClickException`` if Settings fails to construct — required
    env vars missing at CLI entry already fail fast via the same path
    used elsewhere in this module.
    """
    if flag_value is not None:
        # Click's Choice type already validates the value; this is
        # defence-in-depth.
        if flag_value not in ("fixture", "real"):
            raise click.ClickException(f"--mode must be 'fixture' or 'real'; got {flag_value!r}")
        return flag_value
    try:
        from audit_agents.config import Settings

        return str(Settings().audit_agents_mode)  # type: ignore[call-arg]
    except Exception:
        # Settings construction failed (e.g. in a test that doesn't
        # populate env). Default to fixture mode — the fallback matches
        # the Settings default so production deployments with a valid
        # .env always get the right answer, and test harnesses never
        # blow up on this path.
        return "fixture"


# ---------------------------------------------------------------------------
# Test-patch-points (see module docstring).
# ---------------------------------------------------------------------------


async def _build_run_agent(app_pool: asyncpg.Pool) -> Any:
    """Construct the production `run_agent` callable.

    Returns a wrapped `agents.Runner.run` that routes through the Postgres LLM
    cache:

      1. The raw runner delegates to `agents.Runner.run(agent, input=prompt)`
         and normalises the result into an object with `final_output`,
         `usage`, and `dollars` — the shape the pipeline runner expects.
      2. `cache.llm_cache.wrap_runner` wraps the raw runner with
         Postgres-backed get-or-compute so repeat stages on the same
         (model, prompt_version, input) hit the cache.

    Tests monkeypatch this factory to inject a deterministic mock runner.
    """
    from agents import Runner

    from audit_agents.cache.llm_cache import wrap_runner
    from audit_agents.config import VALID_ROLES, model_for

    async def _raw_runner(agent: Any, prompt: str, **kwargs: Any) -> Any:
        """Drive `agents.Runner.run` and return the result untouched.

        The pipeline runner reads `.final_output` and `.usage.total_cost`
        (via `pipeline.accounting.stage_dollars`) from the return value;
        the Agents SDK's `RunResult` carries both, so no post-processing
        is required here.

        The Toolbox comes in via ``kwargs["context"]`` (plumbed by
        `_run_stage_agent` in `pipeline.runner`). It MUST be forwarded
        as `Runner.run(context=...)` so every `@function_tool` can
        resolve `ctx.context.chilecompra` / `.ministries` / `.dipres` /
        `.dequienes` at invocation. Pre-fix this function dropped the
        toolbox on the floor and every tool raised `AttributeError`
        against `NoneType`.
        """
        context = kwargs.get("context")
        if context is None:
            return await Runner.run(agent, input=prompt)
        return await Runner.run(agent, input=prompt, context=context)

    # Build the `prompt_version_for_role` map from the canonical
    # registry so bumping a prompt version in `config/models.yaml`
    # automatically reaches the cache-key hash.
    prompt_version_for_role = {role: model_for(role).prompt_version for role in VALID_ROLES}

    return wrap_runner(
        _raw_runner,
        role_for_agent=lambda agent: str(getattr(agent, "name", "unknown")),
        prompt_version_for_role=prompt_version_for_role,
        pool=app_pool,
    )


async def _stop_when_drained(pool: asyncpg.Pool, stop_event: asyncio.Event) -> None:
    """Default stop-when-drained hook.

    In production `start` runs until SIGTERM — this coroutine is a
    no-op that never returns (the stop_event is set by the signal
    handler installed in `run_pool`). Tests monkeypatch this to flip
    the event once the queue is empty so CliRunner can exercise the
    full path in finite time.
    """
    del pool
    await stop_event.wait()


async def _drain_and_exit_stopper(pool: asyncpg.Pool, stop_event: asyncio.Event) -> None:
    """Poll `provider_jobs` and flip `stop_event` once the queue drains.

    Used by `audit-agents start --drain-and-exit`. Counts queued +
    running rows every poll tick; once both buckets are zero, sets
    the stop_event so `run_pool` returns normally. The empty-queue
    case trips on the very first tick — exit is immediate.

    Poll interval is generous (0.5s) because the draining workers
    themselves hold the bottleneck; a tight loop would just compete
    with them for pool connections.
    """
    poll_interval = 0.5
    while not stop_event.is_set():
        try:
            async with pool.acquire() as conn:
                remaining = await conn.fetchval(
                    "SELECT COUNT(*) FROM provider_jobs WHERE status IN ('queued','running')"
                )
        except Exception:
            # Connection hiccup — try again next tick.
            await asyncio.sleep(poll_interval)
            continue
        if int(remaining or 0) == 0:
            stop_event.set()
            return
        await asyncio.sleep(poll_interval)


def _install_signal_handlers_in_pool() -> bool:
    """Return True in production; tests override to False."""
    return True


# ---------------------------------------------------------------------------
# Root group.
# ---------------------------------------------------------------------------


@click.group(name="audit-agents")
@click.version_option(package_name="audit-agents")
def main() -> None:
    """audit-agents — Chilean provider audit harness."""
    # xAI/Grok compatibility: patch LiteLLM message sanitization once at
    # CLI entry so every subcommand that spins up Runner.run gets the
    # empty-content guard. See audit_agents.obs.litellm_patches for the
    # full rationale (live UBO-stage failure observed 2026-04-20).
    from audit_agents.obs import litellm_patches

    litellm_patches.install()


# ---------------------------------------------------------------------------
# `enqueue`.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# `migrate` — deploy-phase DDL runner.
# ---------------------------------------------------------------------------
#
# Applies pending migrations against the app DB (or a matching fixture
# schema for the three upstream DBs). A thin wrapper around
# `audit_agents.migrations.apply_migrations` that resolves the DSN per
# target and prints per-file status to stdout. `--target all` applies
# app + three upstreams in order; useful for a fresh `just smoke` run.


_MIGRATE_TARGETS = ["app", "chilecompra", "ministries", "dipres", "all"]


@main.command("migrate")
@click.option(
    "--target",
    type=click.Choice(_MIGRATE_TARGETS),
    required=True,
    help="Which DB to migrate (app | chilecompra | ministries | dipres | all).",
)
def migrate_cmd(target: str) -> None:
    """Apply pending migrations against the chosen target DB."""
    from pathlib import Path

    migrations_dir = Path(__file__).resolve().parents[3] / "migrations"
    if not migrations_dir.is_dir():
        raise click.ClickException(
            f"migrations directory not found: {migrations_dir} (is the repo layout intact?)"
        )
    try:
        _run_async(_run_migrate(target=target, migrations_dir=migrations_dir))
    except asyncpg.PostgresError as exc:  # pragma: no cover - covered by integration path
        raise click.ClickException(f"migration failed: {exc}") from exc


async def _run_migrate(*, target: str, migrations_dir: Any) -> None:
    from audit_agents.migrations import apply_migrations

    if target == "all":
        plan = [
            ("app", _app_dsn()),
            ("chilecompra", _chilecompra_dsn()),
            ("ministries", _ministries_dsn()),
            ("dipres", _dipres_dsn()),
        ]
    else:
        plan = [(target, _dsn_for_migrate_target(target))]

    for sub_target, dsn in plan:
        click.echo(f"== {sub_target} ==")
        # Use a dedicated small pool so a failure drops cleanly.
        pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=2)
        assert pool is not None
        try:
            # Determine what is pending BEFORE we apply so we can emit
            # the "skipped" lines without re-reading schema_migrations.
            files_before: list[str]
            if sub_target == "app":
                files_before = sorted(p.name for p in migrations_dir.glob("*.sql"))
            else:
                files_before = [f"fixture_{sub_target}"]
            applied = await apply_migrations(
                pool,
                migrations_dir,
                target=sub_target,  # type: ignore[arg-type]
            )
            applied_set = set(applied)
            for name in files_before:
                if name in applied_set:
                    click.echo(f"applied: {name}")
                else:
                    click.echo(f"skipped: {name} already applied")
        finally:
            await pool.close()


def _ministries_dsn() -> str:
    dsn = os.environ.get("MINISTRIES_DSN")
    if not dsn:
        raise click.ClickException("MINISTRIES_DSN not set; populate .env")
    return dsn


def _dipres_dsn() -> str:
    dsn = os.environ.get("DIPRES_DSN")
    if not dsn:
        raise click.ClickException("DIPRES_DSN not set; populate .env")
    return dsn


def _dsn_for_migrate_target(target: str) -> str:
    if target == "app":
        return _app_dsn()
    if target == "chilecompra":
        return _chilecompra_dsn()
    if target == "ministries":
        return _ministries_dsn()
    if target == "dipres":
        return _dipres_dsn()
    raise click.ClickException(f"unknown target {target!r}")


# ---------------------------------------------------------------------------
# `seed-fixtures` — deploy-phase synthetic data loader.
# ---------------------------------------------------------------------------
#
# Inserts N synthetic providers across the three upstream DBs so the
# pipeline has something to chew on during a smoke run. RUTs are
# deterministic (starting at 10000001-K) with valid Chilean DVs so any
# downstream DV-validation pattern accepts them. Idempotent via
# ON CONFLICT DO NOTHING on primary keys.


@main.command("seed-fixtures")
@click.option(
    "--providers",
    type=int,
    required=True,
    help="Number of synthetic providers to seed across all three upstream DBs.",
)
@click.option(
    "--year",
    type=int,
    default=2025,
    help="Fiscal year stamped on synthetic rows (default 2025).",
)
@click.option(
    "--mode",
    type=click.Choice(["fixture", "real"]),
    default=None,
    help=(
        "Override AUDIT_AGENTS_MODE. seed-fixtures only operates in "
        "fixture mode; passing 'real' is a hard error to prevent "
        "synthetic data from ever touching a real upstream DB."
    ),
)
def seed_fixtures_cmd(providers: int, year: int, mode: str | None) -> None:
    """Insert N synthetic providers into chilecompra/ministries/dipres."""
    if providers < 1:
        raise click.ClickException("--providers must be >= 1")
    effective_mode = _resolve_mode(mode)
    if effective_mode == "real":
        raise click.ClickException(
            "seed-fixtures only makes sense in fixture mode; refusing "
            "to seed synthetic data into real upstream DBs. Re-run with "
            "--mode fixture (or unset AUDIT_AGENTS_MODE=real)."
        )
    counts = _run_async(_run_seed_fixtures(providers=providers, year=year))
    for db_name in ("chilecompra", "ministries", "dipres"):
        click.echo(f"{db_name}: {counts.get(db_name, 0)} rows inserted")


async def _run_seed_fixtures(*, providers: int, year: int) -> dict[str, int]:
    from audit_agents.seed import (
        seed_chilecompra,
        seed_dipres,
        seed_ministries,
        synthetic_provider_ruts,
    )

    ruts = synthetic_provider_ruts(providers)
    counts: dict[str, int] = {}

    pool_cc = await asyncpg.create_pool(dsn=_chilecompra_dsn(), min_size=1, max_size=2)
    assert pool_cc is not None
    try:
        counts["chilecompra"] = await seed_chilecompra(pool_cc, ruts, year=year)
    finally:
        await pool_cc.close()

    pool_min = await asyncpg.create_pool(dsn=_ministries_dsn(), min_size=1, max_size=2)
    assert pool_min is not None
    try:
        counts["ministries"] = await seed_ministries(pool_min, ruts)
    finally:
        await pool_min.close()

    pool_dip = await asyncpg.create_pool(dsn=_dipres_dsn(), min_size=1, max_size=2)
    assert pool_dip is not None
    try:
        counts["dipres"] = await seed_dipres(pool_dip, ruts, year=year)
    finally:
        await pool_dip.close()

    return counts


@main.command("enqueue")
@click.option("--year", type=int, required=True, help="Fiscal year to rank.")
@click.option("--top", type=int, required=True, help="Top-N providers by spend.")
@click.option(
    "--audit-run-id",
    type=str,
    default=None,
    help="Explicit UUID; omit to generate a fresh one.",
)
@click.option(
    "--skip-audited",
    is_flag=True,
    default=False,
    help=(
        "Exclude supplier_ruts already present in audit_results for this "
        "fiscal_year. Oversamples the top-N ranker by 3x and filters, then "
        "slices to --top. Prints a one-line summary of the filter outcome. "
        "If fewer than --top unaudited providers are found, enqueues what "
        "is available and warns on stderr."
    ),
)
@click.option(
    "--mode",
    type=click.Choice(["fixture", "real"]),
    default=None,
    help=(
        "Override AUDIT_AGENTS_MODE for this invocation. "
        "fixture=synthetic pytest schemas; real=externally supplied live DSNs (pulls "
        "top-N from ministries.providers with supplier_code bridge)."
    ),
)
def enqueue_cmd(
    year: int,
    top: int,
    audit_run_id: str | None,
    skip_audited: bool,
    mode: str | None,
) -> None:
    """Seed `provider_jobs` from the top-N providers for YEAR.

    Fixture mode reads from ChilecompraRepo (legacy behaviour); real
    mode reads from MinistriesRepo.list_providers_real. Dispatch lives in
    the ConnectorFacade.

    When ``--skip-audited`` is set, RUTs already present in
    ``audit_results`` for YEAR are filtered out *after* the top-N
    ranker runs — letting operators drain providers 51-100 by spend
    once the first tier has been audited.
    """
    run_id = _coerce_run_id(audit_run_id)
    effective_mode = _resolve_mode(mode)
    inserted, resolved_run_id = _run_async(
        _run_enqueue(
            year=year,
            top_n=top,
            run_id=run_id,
            mode=effective_mode,
            skip_audited=skip_audited,
        )
    )
    click.echo(f"audit_run_id={resolved_run_id}")
    click.echo(f"inserted={inserted}")


async def _run_enqueue(
    *,
    year: int,
    top_n: int,
    run_id: uuid.UUID,
    mode: str,
    skip_audited: bool = False,
) -> tuple[int, uuid.UUID]:
    """Fetch top-N via the mode-aware facade, enqueue rows.

    Goes through the shared ``build_toolbox`` path so the facade is
    constructed the same way here as in ``_run_start``. Test harnesses
    that stub ``build_toolbox`` to bypass the real connectors (e.g.
    ``stub_toolbox_build_acc`` in ``tests/acceptance/conftest.py``) can
    still reach the legacy chilecompra path — when the stubbed toolbox
    doesn't expose a ``facade`` attribute we construct a direct
    ``ChilecompraRepo`` against ``_chilecompra_dsn()``, exactly as the
    previous code did.

    Only the connector(s) the current mode will actually use are
    connected. Fixture mode needs chilecompra; real mode needs
    ministries as well (for the ``list_providers_real`` top-N). Tests
    that provision only a chilecompra fixture DB are unaffected.

    ``skip_audited`` (when True) oversamples the ranker by
    ``SKIP_AUDITED_OVERSAMPLE_FACTOR`` (3x), filters out RUTs already
    present in ``audit_results`` for ``year``, then slices to
    ``top_n``. Emits a one-line summary on stdout and a warning on
    stderr if the filtered pool is smaller than ``top_n``.
    """
    from audit_agents import toolbox as toolbox_mod
    from audit_agents.config import Settings
    from audit_agents.connectors.chilecompra import ChilecompraRepo
    from audit_agents.guards import normalize_rut
    from audit_agents.queue import ops as queue_ops
    from audit_agents.queue.audit_dedup import (
        SKIP_AUDITED_OVERSAMPLE_FACTOR,
        audited_ruts,
    )
    from audit_agents.queue.pool import open_app_pool

    # Override the mode setting for this invocation so the facade built
    # inside ``build_toolbox`` honours the CLI flag. ``model_copy`` keeps
    # SecretStr / Decimal fields intact.
    settings = Settings()  # type: ignore[call-arg]
    settings = settings.model_copy(update={"audit_agents_mode": mode})

    toolbox = toolbox_mod.build_toolbox(settings)
    facade = getattr(toolbox, "facade", None)

    # Determine the ranker's top-N parameter. With --skip-audited we
    # oversample so the post-filter slice still has enough to reach
    # top_n new RUTs. Without the flag we pass top_n through unchanged
    # — the existing test_enqueue_mode tests assert the facade is
    # called with exactly top_n, and legacy behaviour must not change.
    fetch_n = top_n * SKIP_AUDITED_OVERSAMPLE_FACTOR if skip_audited else top_n

    providers: list[Any]
    if facade is not None:
        # Production path: fetch through the facade. We connect only the
        # connectors the current mode needs so legacy CLI tests that
        # provision only the chilecompra DB keep working in fixture mode.
        await toolbox.chilecompra.connect()
        if mode == "real":
            await toolbox.ministries.connect()
        try:
            providers = list(await facade.list_top_providers(year=year, top_n=fetch_n))
        finally:
            if mode == "real":
                await toolbox.ministries.close()
            await toolbox.chilecompra.close()
    else:
        # Legacy / stub path: the test harness short-circuited
        # build_toolbox, so build a throwaway ChilecompraRepo from env
        # and call the fixture method directly.
        repo = ChilecompraRepo(dsn=_chilecompra_dsn())
        await repo.connect()
        try:
            providers = list(await repo.list_top_providers(year, fetch_n))
        finally:
            await repo.close()

    app_pool = await open_app_pool(_app_dsn())
    try:
        if skip_audited:
            # Fetch the already-audited canonical-dashed set from the app
            # DB, then filter the ranker output. Oversampling above gives
            # us headroom; anything beyond top_n after the filter is
            # discarded via the slice.
            already = await audited_ruts(app_pool, fiscal_year=year)
            filtered: list[Any] = []
            skipped = 0
            for p in providers:
                try:
                    canonical = normalize_rut(p.supplier_rut)
                except Exception:
                    # Defensive: a malformed RUT from upstream can't be
                    # safely compared against the audited set. Pass it
                    # through rather than silently dropping — the enqueue
                    # layer will see it and record whatever the UPSERT
                    # path does with an odd shape.
                    filtered.append(p)
                    continue
                if canonical in already:
                    skipped += 1
                    continue
                filtered.append(p)

            final_providers = filtered[:top_n]
            if len(final_providers) < top_n:
                click.echo(
                    f"warning: only {len(final_providers)} unaudited providers "
                    f"found; enqueueing all available",
                    err=True,
                )
            click.echo(f"filtered={skipped} already-audited; enqueueing={len(final_providers)} new")
            providers = final_providers

        rows = [
            queue_ops.EnqueueRow(
                audit_run_id=run_id,
                supplier_rut=p.supplier_rut,
                fiscal_year=year,
                priority=5,
            )
            for p in providers
        ]
        inserted = await queue_ops.enqueue(app_pool, audit_run_id=run_id, rows=rows)
    finally:
        await app_pool.close()
    return inserted, run_id


# ---------------------------------------------------------------------------
# `start`.
# ---------------------------------------------------------------------------


@main.command("start")
@click.option("--workers", type=int, default=6, help="Number of worker coroutines.")
@click.option(
    "--audit-run-id",
    type=str,
    default=None,
    help="Optional run-id context marker; all logs tagged with it.",
)
@click.option(
    "--drain-and-exit",
    is_flag=True,
    default=False,
    help=(
        "Exit cleanly once provider_jobs has no queued/running rows. "
        "For smoke-test / CI flows where the supervisor should terminate "
        "after the queue drains rather than running forever."
    ),
)
@click.option(
    "--mode",
    type=click.Choice(["fixture", "real"]),
    default=None,
    help=(
        "Override AUDIT_AGENTS_MODE for this invocation. fixture=synthetic "
        "schemas; real=externally supplied live DSNs. Pipeline stages dispatch "
        "via the ConnectorFacade wired into the toolbox."
    ),
)
def start_cmd(
    workers: int,
    audit_run_id: str | None,
    drain_and_exit: bool,
    mode: str | None,
) -> None:
    """Run the supervisor until SIGTERM (or queue drain with --drain-and-exit)."""
    run_id = _coerce_run_id(audit_run_id)
    effective_mode = _resolve_mode(mode)
    try:
        _run_async(
            _run_start(
                workers=workers,
                run_id=run_id,
                drain_and_exit=drain_and_exit,
                mode=effective_mode,
            )
        )
    except KeyboardInterrupt:
        click.echo("interrupted", err=True)
        raise SystemExit(130) from None


async def _run_start(
    *,
    workers: int,
    run_id: uuid.UUID,
    drain_and_exit: bool = False,
    mode: str = "fixture",
) -> None:
    from audit_agents.config import Settings
    from audit_agents.pipeline import pool as _pool_mod
    from audit_agents.queue.pool import open_app_pool

    del run_id  # currently only used for log-context.

    # Read cap defaults from Settings so the two caps flow through as separate
    # values. The ``mode`` argument overrides ``settings.audit_agents_mode`` so
    # the facade built inside build_toolbox sees the CLI flag value (or the env
    # fallback). ``model_copy(update=...)`` keeps the other fields intact,
    # including SecretStr wrappers around the LLM keys.
    settings = Settings()  # type: ignore[call-arg]
    settings = settings.model_copy(update={"audit_agents_mode": mode})
    app_pool_instance = await open_app_pool(_app_dsn())
    # Invoke the factory tolerantly: tests may monkeypatch `_build_run_agent`
    # with a zero-arg lambda, whereas the production implementation is async +
    # app_pool-taking. Try the production signature first, then fall back, then
    # await if the result is a coroutine.
    import inspect

    try:
        factory_result = _build_run_agent(app_pool_instance)
    except TypeError:
        factory_result = _build_run_agent()  # type: ignore[call-arg]
    if inspect.iscoroutine(factory_result):
        run_agent = await factory_result
    else:
        run_agent = factory_result
    install_signals = _install_signal_handlers_in_pool()
    stop_event = asyncio.Event()

    # Build + connect the real Toolbox so every tool call resolves
    # `ctx.context.chilecompra` / `.ministries` / `.dipres` / `.dequienes` to a
    # live connector instead of None. This block is load-bearing.
    #
    # Resolution uses module-level `build_toolbox` lookup so tests can
    # `monkeypatch.setattr(audit_agents.toolbox, "build_toolbox", ...)`
    # without reaching inside this function.
    from audit_agents import toolbox as _toolbox_mod

    toolbox = _toolbox_mod.build_toolbox(settings, app_pool=app_pool_instance)

    # Startup healthchecks — `SELECT 1` on each asyncpg-backed
    # connector. On failure we fail LOUDLY with a ClickException rather
    # than proceeding into the drain, where the same DSN error would
    # resurface 6 workers x N jobs times in an interleaved mess. One
    # up-front failure, one clean exit.
    connected: list[tuple[str, Any]] = []
    dequienes_opened = False
    try:
        for name, repo in (
            ("CHILECOMPRA_DSN", toolbox.chilecompra),
            ("MINISTRIES_DSN", toolbox.ministries),
            ("DIPRES_DSN", toolbox.dipres),
        ):
            try:
                await repo.connect()
            except Exception as exc:
                raise click.ClickException(
                    f"audit-agents start: upstream DSN {name} is not reachable "
                    f"(connect failed: {type(exc).__name__}: {exc})"
                ) from exc
            connected.append((name, repo))
            try:
                await repo.healthcheck()
            except Exception as exc:
                raise click.ClickException(
                    f"audit-agents start: upstream DSN {name} is not reachable "
                    f"(healthcheck failed: {type(exc).__name__}: {exc})"
                ) from exc
        # DeQuienes uses an httpx.AsyncClient built in `__init__`; no
        # explicit connect is required. We still track it for clean
        # teardown via `aclose()`.
        dequienes_opened = True

        # With --drain-and-exit we install an active polling stopper
        # that flips the stop_event once the queue drains. The default
        # hook (awaits forever) is preserved for production `start`
        # invocations.
        stopper = _drain_and_exit_stopper if drain_and_exit else _stop_when_drained
        stop_watcher = asyncio.create_task(stopper(app_pool_instance, stop_event))
        try:
            await _pool_mod.run_pool(
                toolbox=toolbox,
                app_pool=app_pool_instance,
                n_workers=workers,
                stop_event=stop_event,
                lease_seconds=300,
                heartbeat_tick_seconds=60.0,
                daily_cap_usd=settings.daily_cap_usd,
                per_provider_cap_usd=settings.per_provider_cap_usd,
                run_agent=run_agent,
                idle_sleep_seconds=0.1,
                cap_pause_seconds=1.0,
                install_signal_handlers=install_signals,
            )
        finally:
            stop_watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stop_watcher
    finally:
        # Graceful teardown in reverse order — DeQuienes first (it has
        # the fastest socket), then asyncpg pools. Each close is
        # best-effort: we suppress exceptions so a partial-startup
        # failure (one repo connected, healthcheck on the next one
        # blew up) still closes what we opened.
        if dequienes_opened:
            with contextlib.suppress(Exception):
                await toolbox.dequienes.aclose()
        for _name, repo in reversed(connected):
            with contextlib.suppress(Exception):
                await repo.close()
        await app_pool_instance.close()


# ---------------------------------------------------------------------------
# `status`.
# ---------------------------------------------------------------------------


@main.command("status")
def status_cmd() -> None:
    """Print queued/running/done counts + today's daily_usd_spent meter."""
    buckets, meter = _run_async(_run_status())
    for name in ("queued", "running", "done", "failed", "cost_exceeded"):
        click.echo(f"{name}: {buckets.get(name, 0)}")
    click.echo(f"daily_usd_spent: {meter}")


async def _run_status() -> tuple[dict[str, int], Decimal]:
    from audit_agents.queue.pool import open_app_pool

    app_pool = await open_app_pool(_app_dsn())
    try:
        async with app_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT status, COUNT(*) AS n FROM provider_jobs GROUP BY status"
            )
            meter_raw = await conn.fetchval(
                "SELECT value FROM harness_meters "
                "WHERE metric_name = 'daily_usd_spent' AND metric_date = current_date"
            )
    finally:
        await app_pool.close()
    buckets: dict[str, int] = {row["status"]: int(row["n"]) for row in rows}
    meter = Decimal("0") if meter_raw is None else Decimal(str(meter_raw))
    return buckets, meter


# ---------------------------------------------------------------------------
# `replay`.
# ---------------------------------------------------------------------------


@main.command("replay")
@click.option("--job-id", type=int, required=True, help="Provider_jobs.id to replay.")
@click.option(
    "--audit-run-id",
    type=str,
    default=None,
    help="New run-id; omit to generate a fresh one.",
)
def replay_cmd(job_id: int, audit_run_id: str | None) -> None:
    """Re-enqueue a single job under a new audit_run_id."""
    new_run_id = _coerce_run_id(audit_run_id)
    resolved = _run_async(_run_replay(job_id=job_id, run_id=new_run_id))
    click.echo(f"replayed job_id={job_id} under audit_run_id={resolved}")


async def _run_replay(*, job_id: int, run_id: uuid.UUID) -> uuid.UUID:
    from audit_agents.queue import ops as queue_ops
    from audit_agents.queue.pool import open_app_pool

    app_pool = await open_app_pool(_app_dsn())
    try:
        async with app_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT supplier_rut, fiscal_year, priority FROM provider_jobs WHERE id = $1",
                job_id,
            )
        if row is None:
            raise click.ClickException(f"no provider_jobs row with id={job_id}")
        enqueue_row = queue_ops.EnqueueRow(
            audit_run_id=run_id,
            supplier_rut=row["supplier_rut"],
            fiscal_year=int(row["fiscal_year"]),
            priority=int(row["priority"]),
        )
        await queue_ops.enqueue(app_pool, audit_run_id=run_id, rows=[enqueue_row])
    finally:
        await app_pool.close()
    return run_id


# ---------------------------------------------------------------------------
# `results` — auditor read API.
# ---------------------------------------------------------------------------


@main.command("results")
@click.option(
    "--severity",
    type=click.Choice(["NONE", "LOW", "MEDIUM", "HIGH", "CRITICAL", "UNDETERMINED"]),
    required=True,
)
@click.option("--year", type=int, required=True, help="Fiscal year filter.")
@click.option(
    "--format",
    "format_",
    type=click.Choice(["md", "json"]),
    default="md",
    help="Output format (default md).",
)
def results_cmd(severity: str, year: int, format_: str) -> None:
    """Print audit_results filtered by severity + fiscal_year.

    Markdown groups by severity (one group per invocation since we
    filter on one severity), inlines the summarizer narrative, and
    resolves every `EvidenceRef.locator` via `lineage.resolve` so the
    raw pipeline_state fragment appears next to its locator string.

    RUTs are RAW in output.
    """
    payload = _run_async(_run_results(severity=severity, year=year))
    if format_ == "json":
        click.echo(json.dumps(payload, default=str))
        return
    click.echo(_render_markdown(severity=severity, year=year, rows=payload))


async def _run_results(*, severity: str, year: int) -> list[dict[str, Any]]:
    from audit_agents.lineage import resolve as lineage_resolve
    from audit_agents.queue.pool import open_app_pool

    # The auditor read path runs against `audit_reader` when the operator has
    # set AUDIT_AGENTS_READER_DSN. Writes would fail at the DB layer, which is
    # the point.
    app_pool = await open_app_pool(_reader_dsn())
    try:
        async with app_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT audit_run_id, supplier_rut, fiscal_year, aggregate_severity, "
                "       profile_json, provider_profile, note, total_dollars "
                "FROM audit_results "
                "WHERE aggregate_severity = $1 AND fiscal_year = $2 "
                "ORDER BY supplier_rut",
                severity,
                year,
            )
            output: list[dict[str, Any]] = []
            for row in rows:
                profile = _decode_jsonb(row["provider_profile"] or row["profile_json"])
                resolved_refs: list[dict[str, Any]] = []
                if profile and isinstance(profile.get("evidence_refs"), list):
                    for ref in profile["evidence_refs"]:
                        loc = ref.get("locator")
                        if not loc:
                            continue
                        try:
                            resolved = await lineage_resolve(loc, conn)
                        except Exception as exc:  # locator malformed / stale
                            resolved = f"<unresolved: {exc}>"
                        resolved_refs.append({**ref, "resolved": resolved})
                output.append(
                    {
                        "audit_run_id": str(row["audit_run_id"]),
                        "supplier_rut": row["supplier_rut"],
                        "fiscal_year": int(row["fiscal_year"]),
                        "aggregate_severity": row["aggregate_severity"],
                        "profile": profile,
                        "evidence_refs": resolved_refs,
                        "note": row["note"],
                        "total_dollars": str(row["total_dollars"])
                        if row["total_dollars"] is not None
                        else None,
                    }
                )
    finally:
        await app_pool.close()
    return output


def _decode_jsonb(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, str)):
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if isinstance(decoded, dict):
            return decoded
    return None


def _render_markdown(*, severity: str, year: int, rows: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    lines.append(f"# Audit results — severity={severity}, fiscal_year={year}")
    lines.append("")
    lines.append(f"## {severity}")
    lines.append("")
    if not rows:
        lines.append("_No results found._")
        return "\n".join(lines)
    for row in rows:
        rut = row["supplier_rut"]
        profile = row.get("profile") or {}
        confidence = profile.get("confidence", "n/a")
        lines.append(f"### {rut} (severity={severity}, confidence={confidence})")
        lines.append("")
        narrative = profile.get("narrative") or row.get("note") or ""
        if narrative:
            lines.append(narrative)
            lines.append("")
        if row.get("evidence_refs"):
            lines.append("**Evidence:**")
            lines.append("")
            for ref in row["evidence_refs"]:
                loc = ref.get("locator", "")
                resolved = ref.get("resolved", "")
                kind = ref.get("kind", "evidence")
                lines.append(f"- `{loc}` → ({kind}) `{resolved}`")
            lines.append("")
        note = row.get("note")
        if note and note != narrative:
            lines.append(f"_Note:_ {note}")
            lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


def _coerce_run_id(raw: str | None) -> uuid.UUID:
    if raw is None:
        return uuid.uuid4()
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise click.ClickException(f"--audit-run-id must be a UUID: {exc}") from exc


__all__ = [
    "enqueue_cmd",
    "main",
    "migrate_cmd",
    "replay_cmd",
    "results_cmd",
    "seed_fixtures_cmd",
    "start_cmd",
    "status_cmd",
]
