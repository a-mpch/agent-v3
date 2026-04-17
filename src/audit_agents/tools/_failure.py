"""Canonical `failure_error_function` helper for every `@function_tool`.

Moved out of `tools/__init__.py` so individual tool modules can import
it without tripping a circular import (`tools/__init__.py` re-exports
every tool module; those modules must import the helper at module
load).

Contract: see `failure_error` docstring.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# Exception types that ALWAYS indicate a bug in `audit-agents` itself
# (not in any upstream repo). These were the shapes the pre-fix
# None-toolbox bug produced — `AttributeError: 'NoneType' object has
# no attribute …`, `TypeError: ... is not callable` if a stub is the
# wrong shape, etc.
#
# Surfacing them to the LLM as the same terse "failed: <ExcType>"
# string the "upstream is temporarily unavailable" path uses LET THE
# LLM HALLUCINATE plausible narratives over broken tooling (pre-fix
# smoke runs literally claimed the circuit breaker was open
# when the circuit breaker had never even been consulted). The
# narrowed helper adds an `INTERNAL_ERROR` prefix AND a truncated
# message so an internal bug is unmistakable in logs / traces and the
# LLM's conditioning tells it "stop reasoning, this is a bug".
_INTERNAL_ERROR_TYPES: tuple[type[BaseException], ...] = (
    AttributeError,
    TypeError,
    KeyError,
    NameError,
    NotImplementedError,
)

# Hard cap on the embedded repr so a pathologically large message
# can't blow up prompt budgets on its way back to the LLM.
_INTERNAL_ERROR_MSG_CAP: int = 200


def failure_error(tool_name: str) -> Callable[[Any, Exception], str]:
    """Build a `failure_error_function` for a `@function_tool`.

    Contract:

    * For upstream / infra failures (anything NOT in
      `_INTERNAL_ERROR_TYPES`) return the terse
      ``"<tool_name> failed: <ExcType>"`` string — the shape
      `tests/tools/test_failure_strings.py` pins and the shape the
      LLM agents are conditioned on as "upstream unavailable, move on".
    * For internal-bug failures (AttributeError / TypeError / KeyError
      / NameError / NotImplementedError) return an
      ``INTERNAL_ERROR``-prefixed string that carries a truncated
      repr of the exception. This unmistakably flags "this is an
      audit-agents bug, not an upstream issue" — so operators
      grepping logs, reviewers reading pipeline traces, AND the LLM
      reasoning over the tool output all see the same unambiguous
      signal.

    Args:
        tool_name: the canonical tool name. Embedded in both return
            shapes so logs show which tool tripped.

    Returns:
        A `(ctx, err) -> str` function. `ctx` is ignored (kept in the
        signature so this is drop-in compatible with
        `@function_tool(failure_error_function=...)`).
    """

    def _inner(ctx: Any, err: Exception) -> str:
        del ctx  # unused — kept for the Agents SDK contract
        if isinstance(err, _INTERNAL_ERROR_TYPES):
            raw = f"{err!s}"
            if len(raw) > _INTERNAL_ERROR_MSG_CAP:
                raw = raw[:_INTERNAL_ERROR_MSG_CAP] + "…"
            return f"{tool_name} INTERNAL_ERROR: {type(err).__name__}: {raw}"
        return f"{tool_name} failed: {type(err).__name__}"

    return _inner


__all__ = ["failure_error"]
