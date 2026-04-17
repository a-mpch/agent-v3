"""xAI (Grok) compatibility patches for LiteLLM.

Why this exists
---------------
Grok's ``v1/chat/completions`` endpoint rejects assistant messages
whose ``content`` is empty/None — even when ``tool_calls`` is
populated. OpenAI accepts the shape (the SDK convention is "content
is optional in the presence of tool calls"). LiteLLM forwards the
request verbatim, so the mismatch surfaces as::

    litellm.BadRequestError: XaiException - {"code":"Client specified
    an invalid argument","error":"Invalid request content: Each
    message must have at least one content element."}

Observed in a live UBO-stage run on 2026-04-20: every job failed with
this error once the Phase-10 toolbox-wiring fix was in place and
real multi-turn tool calls were reaching xAI.

Design
------
We wrap ``litellm.acompletion`` and ``litellm.completion`` once at
process startup. The wrapper walks the ``messages`` kwarg in-place
and:

- replaces empty/None ``content`` on an assistant message with
  ``tool_calls`` with a single space ``" "`` — semantically inert
  (ignored by both OpenAI and xAI) but satisfies the validator;
- replaces empty/None ``content`` on a tool-result message with the
  literal string ``"(empty)"`` — preserves the "tool ran and returned
  nothing" semantics the LLM needs to continue reasoning.

Idempotency is enforced via a module-level ``_INSTALLED`` flag so
repeated ``install()`` calls (tests, multiple CLI entrypoints) do
not re-wrap the callable.

Scope
-----
Messages without ``tool_calls`` that have empty content are LEFT
ALONE — that is not our bug to fix. Non-dict entries (some internal
SDK shapes) are skipped defensively.

Registration
------------
Call ``install()`` once from the CLI entrypoint, before any
``Runner.run`` is invoked. See ``audit_agents.cli.__init__`` for the
actual call site.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_INSTALLED: bool = False
"""Module-level flag that prevents `install()` from re-wrapping."""

_ORIGINAL_ACOMPLETION: Any = None
_ORIGINAL_COMPLETION: Any = None

_PLACEHOLDER_ASSISTANT = " "
"""Single space — semantically inert but non-empty, satisfies xAI validator."""

_PLACEHOLDER_TOOL = "(empty)"
"""Tool-result placeholder — preserves "tool ran, returned nothing" semantics."""

_PLACEHOLDER_GENERIC = "(no content)"
"""Fallback placeholder for any other role that somehow has empty content."""

_DEBUG_DUMP_DIR = os.environ.get("AUDIT_LITELLM_DUMP_DIR", "")
"""Set to a directory path to dump request messages for debugging.

When non-empty, every patched call writes a JSON file there. Production
deploys leave it empty. Useful for catching shape mismatches that the
patch misses.
"""


def _patch_messages(messages: Iterable[Any]) -> int:
    """Mutate the messages list in-place to satisfy xAI's content-non-empty rule.

    Operates on dict entries only; non-dict entries (e.g., some SDK
    internal Pydantic shapes) are skipped so we never raise inside a
    hot request path.

    Returns the number of messages mutated so callers can observe patch
    activity for diagnostics.
    """
    mutated = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        empty = content is None or content == "" or content == []
        if not empty:
            continue
        if role == "assistant":
            # xAI rejects assistant with empty content regardless of tool_calls;
            # the strict version of the validator requires *every* message
            # to carry at least one content element. Previous narrower rule
            # (only-when-tool_calls) missed the case where an assistant reply
            # after a tool call produced no text.
            msg["content"] = _PLACEHOLDER_ASSISTANT
            mutated += 1
        elif role == "tool":
            msg["content"] = _PLACEHOLDER_TOOL
            mutated += 1
        elif role in ("system", "user", "function"):
            msg["content"] = _PLACEHOLDER_GENERIC
            mutated += 1
    return mutated


def _dump_messages(messages: Any, mutated: int) -> None:
    """Write messages to a debug file if AUDIT_LITELLM_DUMP_DIR is set."""
    if not _DEBUG_DUMP_DIR:
        return
    try:
        dump_dir = Path(_DEBUG_DUMP_DIR)
        dump_dir.mkdir(parents=True, exist_ok=True)
        fname = dump_dir / f"msgs-{int(time.time() * 1000)}.json"
        payload: list[Any] = []
        for m in messages or []:
            if isinstance(m, dict):
                payload.append(m)
            else:
                payload.append({"__repr__": repr(m)})
        fname.write_text(
            json.dumps({"mutated": mutated, "messages": payload}, default=str, indent=2)
        )
    except Exception:  # pragma: no cover — diagnostics must never break the request
        pass


def install() -> None:
    """Register the message-patching wrappers around ``litellm.[a]completion``.

    Idempotent: re-invocation is a no-op. The original callables are
    captured once so tests can reset state with ``_INSTALLED = False``
    and re-install against a fresh monkeypatched ``acompletion``.
    """
    global _INSTALLED, _ORIGINAL_ACOMPLETION, _ORIGINAL_COMPLETION

    if _INSTALLED:
        return

    import litellm

    _ORIGINAL_ACOMPLETION = litellm.acompletion
    _ORIGINAL_COMPLETION = litellm.completion

    async def _patched_acompletion(*args: Any, **kwargs: Any) -> Any:
        messages = kwargs.get("messages")
        mutated = 0
        if messages is not None:
            mutated = _patch_messages(messages)
            _dump_messages(messages, mutated)
        return await _ORIGINAL_ACOMPLETION(*args, **kwargs)

    def _patched_completion(*args: Any, **kwargs: Any) -> Any:
        messages = kwargs.get("messages")
        mutated = 0
        if messages is not None:
            mutated = _patch_messages(messages)
            _dump_messages(messages, mutated)
        return _ORIGINAL_COMPLETION(*args, **kwargs)

    litellm.acompletion = _patched_acompletion
    litellm.completion = _patched_completion
    _INSTALLED = True


__all__ = ["_patch_messages", "install"]
