"""Tracing is disabled by default.

Default: tracing is DISABLED on import (`set_tracing_disabled(True)` gets
called at import time). `AUDIT_AGENTS_TRACING=1` flips it on.

`audit_trace(name, group_id=...)` is an async context manager; when
disabled it must be a no-op (no call to the SDK's `agents.trace(...)`
factory), and when enabled it must delegate to `agents.trace(name=name,
group_id=group_id)`.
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
    # Drop config too so `settings` re-reads env.
    for name in list(sys.modules):
        if name == "audit_agents.config":
            del sys.modules[name]
    return importlib.import_module("audit_agents.obs.tracing")


@pytest.fixture(autouse=True)
def _clear_module(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensure each test starts with a fresh import of the tracing module."""
    monkeypatch.delenv("AUDIT_AGENTS_TRACING", raising=False)
    yield


def test_is_tracing_enabled_default_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AUDIT_AGENTS_TRACING", raising=False)
    tracing = _force_reimport()
    assert tracing.is_tracing_enabled() is False  # type: ignore[attr-defined]


def test_is_tracing_enabled_env_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDIT_AGENTS_TRACING", "1")
    tracing = _force_reimport()
    assert tracing.is_tracing_enabled() is True  # type: ignore[attr-defined]


def test_set_tracing_disabled_called_on_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a fresh import, the SDK's `set_tracing_disabled(True)` runs.

    We monkeypatch the SDK entry point BEFORE forcing a re-import, then
    check the spy was called with `True` (default-off).
    """
    monkeypatch.delenv("AUDIT_AGENTS_TRACING", raising=False)

    calls: list[bool] = []

    def _spy(disabled: bool) -> None:
        calls.append(disabled)

    # Patch the SDK module so the re-import of our tracing module sees the spy.
    import agents as agents_mod

    monkeypatch.setattr(agents_mod, "set_tracing_disabled", _spy)
    _force_reimport()
    assert calls, "expected set_tracing_disabled to be called at import time"
    assert calls[-1] is True


async def test_audit_trace_noop_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """`audit_trace(...)` must not invoke `agents.trace(...)` when disabled."""
    monkeypatch.delenv("AUDIT_AGENTS_TRACING", raising=False)
    tracing = _force_reimport()

    trace_calls: list[tuple[str, str | None]] = []

    import agents as agents_mod

    _real_trace = agents_mod.trace

    def _spy_trace(*args: object, **kwargs: object) -> object:
        trace_calls.append((str(kwargs.get("workflow_name") or args[0]), kwargs.get("group_id")))  # type: ignore[arg-type]
        return _real_trace(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(agents_mod, "trace", _spy_trace)

    async with tracing.audit_trace("stage:orders", group_id="job-42"):  # type: ignore[attr-defined]
        pass

    assert trace_calls == [], (
        f"audit_trace must not call agents.trace when disabled, got {trace_calls!r}"
    )


async def test_audit_trace_delegates_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDIT_AGENTS_TRACING", "1")
    tracing = _force_reimport()

    trace_calls: list[dict[str, object]] = []

    class _FakeTrace:
        def __enter__(self) -> _FakeTrace:
            return self

        def __exit__(self, *a: object) -> None:
            return None

    def _spy_trace(*args: object, **kwargs: object) -> object:
        trace_calls.append(
            {
                "workflow_name": kwargs.get("workflow_name") or (args[0] if args else None),
                "group_id": kwargs.get("group_id"),
            }
        )
        return _FakeTrace()

    import agents as agents_mod

    monkeypatch.setattr(agents_mod, "trace", _spy_trace)

    async with tracing.audit_trace("stage:orders", group_id="job-42"):  # type: ignore[attr-defined]
        pass

    assert len(trace_calls) == 1
    call = trace_calls[0]
    assert call["workflow_name"] == "stage:orders"
    assert call["group_id"] == "job-42"


def test_run_config_pii_safe_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    """`pii_safe_run_config()` must return a RunConfig with trace_include_sensitive_data=False."""
    monkeypatch.delenv("AUDIT_AGENTS_TRACING", raising=False)
    tracing = _force_reimport()

    cfg = tracing.pii_safe_run_config()  # type: ignore[attr-defined]
    assert cfg.trace_include_sensitive_data is False
