"""Prompt size discipline for real-data prompt payloads.

Real Chilecompra has 37M purchase_orders rows and 4M tenders; the top
suppliers (e.g. Salud y Vida S.A., ~480B CLP annual spend) produce tens
of thousands of OCs per (supplier, year). Dumping that raw list into a
Grok prompt means:

    10k orders x ~200 chars per row = ~2 MB prompt

which blows past the Grok context window, breaks the stage, and crashes
the drain. This module ships the **stage-layer** half of the mitigation:
before any list-shaped payload crosses the wire to the LLM we serialise
it under `truncate_to_budget`, stop adding items once the running JSON
encoding exceeds ``MAX_PROMPT_DATA_BYTES`` (default 20 KB), and return a
``(items_that_fit, truncated_flag)`` pair so the calling stage can
embed `_truncated: true` in the prompt — the downstream LLM then knows
its view is partial and can caveat the reasoning.

The **connector-layer** half (`suspicious_only=True` kwarg on
`ChilecompraRepo.get_provider_orders`) pairs with this module: callers
pre-filter at the DB so only material rows reach `truncate_to_budget`,
which keeps the truncation "loss" to the long tail rather than the head.

Determinism guardrail: `truncate_to_budget` assumes the caller has
already sorted by priority (highest first). The helper itself never
reorders — it's a pure prefix selector. Callers that want "top N by
amount desc" sort upstream and rely on this invariant.

The byte budget is measured on **UTF-8** encoding of the JSON, not the
raw character count — Spanish accents etc. consume 2 bytes each, which
would otherwise silently inflate the prompt past the declared limit.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

MAX_PROMPT_DATA_BYTES: int = 20_000
"""Hard ceiling for any serialised list-payload sent to an LLM.

20 KB leaves ample margin under Grok's context window after the
surrounding prompt template, tool-call scaffolding, and output
budget are accounted for. Tunable per call via the ``budget_bytes``
kwarg on :func:`truncate_to_budget`.
"""

SUSPICIOUS_AMOUNT_MIN_CLP: int = 20_000_000
"""Fallback suspicious-amount threshold when ``utm_thresholds`` is empty.

650 UTM at the 2025 rate (~CLP 65k / UTM) — the "meaningful spend"
line below which an OC is noise from the auditor's perspective. This
constant is the *fallback* only; production code prefers the
``utm_thresholds`` table when populated. Operators who want to tune can override via a
future ``AUDIT_AGENTS_SUSPICIOUS_MIN_CLP`` Settings field.
"""


def truncate_to_budget(
    items: list[Any],
    *,
    budget_bytes: int = MAX_PROMPT_DATA_BYTES,
) -> tuple[list[Any], bool]:
    """Return ``(items_that_fit_under_budget, truncated_flag)``.

    Serialises the running list; stops adding once
    ``len(json.dumps(...))`` exceeds ``budget_bytes``. Deterministic —
    caller is responsible for pre-sorting so the "most important"
    items sit at the head of the list. The helper never reorders.

    The serialiser uses ``separators=(",", ":")`` for compact JSON
    (worst-case budget for the LLM consumer) and ``default=_json_default``
    so Pydantic instances (`model_dump()`) and ``Decimal`` fields
    round-trip without a ``TypeError``.

    Empty input short-circuits to ``([], False)``.

    Parameters
    ----------
    items
        Pre-sorted list of dicts, Pydantic models, or JSON-able scalars.
    budget_bytes
        UTF-8 byte ceiling. Defaults to :data:`MAX_PROMPT_DATA_BYTES`.

    Returns
    -------
    tuple[list[Any], bool]
        ``(fit_items, truncated)`` — ``truncated`` is ``True`` iff at
        least one input item was dropped.
    """
    if not items:
        return [], False
    fit: list[Any] = []
    for item in items:
        candidate = [*fit, item]
        serialised = json.dumps(candidate, default=_json_default, separators=(",", ":"))
        if len(serialised.encode("utf-8")) > budget_bytes:
            break
        fit.append(item)
    return fit, len(fit) < len(items)


def _json_default(obj: Any) -> Any:
    """JSON encoder fallback for Pydantic models + Decimal fields.

    ``model_dump()`` is preferred for Pydantic v2 instances (returns a
    dict the stdlib encoder can chew); ``Decimal`` becomes a string so
    CLP amounts don't silently lose precision via IEEE-754 floats; any
    other non-JSON-native object falls through to ``str()`` as a
    last-resort escape hatch.
    """
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, Decimal):
        return str(obj)
    return str(obj)


__all__ = [
    "MAX_PROMPT_DATA_BYTES",
    "SUSPICIOUS_AMOUNT_MIN_CLP",
    "truncate_to_budget",
]
