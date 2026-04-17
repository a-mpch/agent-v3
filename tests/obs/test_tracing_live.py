"""Regression coverage for tracing opt-in reaching the SDK.

Pre-fix behaviour: `audit_agents.obs.tracing` called
`agents.set_tracing_disabled(True)` unconditionally at import, so even
with `AUDIT_AGENTS_TRACING=1` the SDK's global disabled flag stayed
True and every `agents.trace(...)` factory short-circuited to
`NoOpTrace`. The opt-in was effectively dead.

Post-fix behaviour:

  1. At import time the SDK global matches the env opt-in (on when the
     operator exports `AUDIT_AGENTS_TRACING=1`, off otherwise).
  2. Inside `audit_trace(...)` with tracing enabled, the SDK's manual
     disabled flag is False so a real trace is emitted; it restores
     the previous flag on exit.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator

import pytest


def _force_reimport() -> object:
    """Drop + re-import `audit_agents.obs.tracing` to re-run on-import hooks."""
    for name in list(sys.modules):
        if name == "audit_agents.obs.tracing":
            del sys.modules[name]
    for name in list(sys.modules):
        if name == "audit_agents.config":
            del sys.modules[name]
    return importlib.import_module("audit_agents.obs.tracing")


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AUDIT_AGENTS_TRACING", raising=False)
    yield


def _sdk_disabled() -> bool:
    """Read the SDK's current manual disabled flag (DefaultTraceProvider)."""
    from agents.tracing import get_trace_provider

    provider = get_trace_provider()
    manual = getattr(provider, "_manual_disabled", None)
    if manual is not None:
        return bool(manual)
    return bool(getattr(provider, "_disabled", True))


def test_sdk_disabled_flag_matches_env_on_import_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default (no env var) — SDK is disabled after import."""
    monkeypatch.delenv("AUDIT_AGENTS_TRACING", raising=False)
    _force_reimport()
    assert _sdk_disabled() is True


def test_sdk_disabled_flag_flips_on_when_env_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `AUDIT_AGENTS_TRACING=1`, the SDK global must be False after import."""
    monkeypatch.setenv("AUDIT_AGENTS_TRACING", "1")
    _force_reimport()
    assert _sdk_disabled() is False


async def test_audit_trace_enables_sdk_for_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside `audit_trace(...)` the SDK global must be False.

    This is the load-bearing guarantee — if the SDK stays disabled inside
    the context manager, `agents.trace(...)` returns a `NoOpTrace` and
    no actual trace is exported. The fix wraps the body in an explicit
    `set_tracing_disabled(False)` toggle.
    """
    monkeypatch.setenv("AUDIT_AGENTS_TRACING", "1")
    tracing = _force_reimport()

    observed: list[bool] = []

    async with tracing.audit_trace("stage:orders", group_id="job-1"):  # type: ignore[attr-defined]
        observed.append(_sdk_disabled())

    assert observed == [False], (
        f"SDK disabled flag must be False inside an enabled audit_trace, got {observed!r}"
    )


async def test_audit_trace_restores_flag_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leaving `audit_trace(...)` must restore the prior SDK flag."""
    monkeypatch.setenv("AUDIT_AGENTS_TRACING", "1")
    tracing = _force_reimport()

    # Force a known starting state: manually disable tracing at the SDK
    # level even though the env says it should be enabled; the context
    # manager must still enable inside + restore to this manual setting.
    import agents as agents_sdk

    agents_sdk.set_tracing_disabled(True)
    assert _sdk_disabled() is True

    async with tracing.audit_trace("stage:orders", group_id="job-2"):  # type: ignore[attr-defined]
        assert _sdk_disabled() is False  # enabled inside

    assert _sdk_disabled() is True, "previous SDK disabled state must be restored"
