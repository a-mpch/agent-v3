"""Tracing defaults.

Import-time: call `agents.set_tracing_disabled(not is_tracing_enabled())`
so the SDK's built-in OpenAI trace dashboard shipment matches the
`AUDIT_AGENTS_TRACING` opt-in state at import time. Default is OFF.

The module exposes three public names:

  * `is_tracing_enabled()` — honours the current env / settings state.
  * `audit_trace(workflow_name, *, group_id=None)` — async context
    manager. No-op when tracing is disabled; wraps
    `agents.trace(workflow_name=..., group_id=...)` (a synchronous
    context manager returned by the SDK) when enabled, toggling the
    SDK's global disabled flag for the duration of the block so
    `agents.trace(...)` actually emits a trace instead of returning a
    `NoOpTrace` (the SDK short-circuits to `NoOpTrace` whenever its
    global disabled flag is True).
  * `pii_safe_run_config()` — helper for remote tracing cases where an
    operator explicitly wants a trace but WITHOUT raw payloads. Returns
    a `RunConfig(trace_include_sensitive_data=False)`.

Why we re-read the env each call rather than caching: tests flip
`AUDIT_AGENTS_TRACING` via monkeypatch and expect to see the flip take
effect immediately. Production readers only pay one env-lookup per
stage, which is cheap.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import agents as agents_sdk

if TYPE_CHECKING:  # pragma: no cover — import cost avoidance only
    from collections.abc import AsyncIterator


def is_tracing_enabled() -> bool:
    """Return True iff the operator has set `AUDIT_AGENTS_TRACING=1`.

    Every invocation re-reads the env var (no lru_cache) so a test-time flip
    via `monkeypatch.setenv(...)` or an operator re-export is observable
    immediately.
    """
    raw = os.environ.get("AUDIT_AGENTS_TRACING", "")
    if not raw:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Fire the SDK-level disable flag at import time.
# The flag now mirrors the opt-in: ON (disabled=True) when the operator has
# not exported `AUDIT_AGENTS_TRACING=1`, OFF (disabled=False) when they have.
# Pinning the SDK global to True unconditionally — as this module did pre-fix
# — defeated the opt-in: every downstream `agents.trace(...)` returned a
# `NoOpTrace` even when `audit_trace` had been told to enable tracing.
agents_sdk.set_tracing_disabled(not is_tracing_enabled())


def _current_sdk_disabled() -> bool:
    """Best-effort read of the SDK global disabled flag.

    The SDK's `DefaultTraceProvider` tracks state on its singleton via
    `_manual_disabled` / `_disabled`. We prefer the manual override
    because that's what `set_tracing_disabled` drives; fall back to the
    computed flag if the manual override has never been set.
    """
    try:
        provider = agents_sdk.tracing.get_trace_provider()
    except Exception:  # pragma: no cover — SDK always exposes this
        return True
    manual = getattr(provider, "_manual_disabled", None)
    if manual is not None:
        return bool(manual)
    return bool(getattr(provider, "_disabled", True))


@asynccontextmanager
async def audit_trace(
    workflow_name: str,
    *,
    group_id: str | None = None,
) -> AsyncIterator[None]:
    """Wrap a block in an SDK trace iff tracing is currently enabled.

    The SDK's `agents.trace(...)` returns a synchronous context manager
    (see `agents.tracing.create.trace` signature). We wrap it in an
    async context manager so call sites (stage drivers) can `async with`
    uniformly regardless of whether tracing is on.

    Implementation note — the SDK's `agents.trace(...)` factory returns
    a `NoOpTrace` whenever the provider's global `disabled` flag is
    True. So merely calling `agents.trace(...)` isn't enough: we have
    to flip `set_tracing_disabled(False)` for the duration of the block
    (restoring the previous value in `finally`). This keeps production
    "off by default" while honouring the opt-in at the SDK level.

    No-op path (tracing disabled) never calls `agents.trace(...)`, so
    spies in tests can assert that the SDK factory was not invoked.
    """
    if not is_tracing_enabled():
        yield
        return

    previous_disabled = _current_sdk_disabled()
    agents_sdk.set_tracing_disabled(False)
    try:
        with agents_sdk.trace(workflow_name=workflow_name, group_id=group_id):
            yield
    finally:
        agents_sdk.set_tracing_disabled(previous_disabled)


def pii_safe_run_config() -> agents_sdk.RunConfig:
    """Build a `RunConfig` with sensitive data excluded from trace payloads.

    Use this when an operator opts into remote tracing but does not want
    the prompt/response strings (containing raw RUTs) to
    appear in the span. The SDK redacts inputs/outputs while preserving
    span timing and structure.
    """
    return agents_sdk.RunConfig(trace_include_sensitive_data=False)


__all__ = [
    "audit_trace",
    "is_tracing_enabled",
    "pii_safe_run_config",
]
