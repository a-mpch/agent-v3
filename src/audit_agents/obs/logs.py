"""Structured logging helpers.

Three entry points:

  * `configure_structlog(force=False, renderer=None)` — one-time (or
    force-reset) setup of the structlog processor chain. Honours
    `AUDIT_AGENTS_LOG_JSON` (production) vs. dev ConsoleRenderer, but
    tests override by passing `renderer=<callable>`.
  * `get_logger(name)` — returns a bound `structlog.BoundLogger`.
  * `bind_context(*, job_id, worker_id, stage, supplier_rut)` — context
    manager that binds contextvars for the duration of the block and
    un-binds on exit. Every record emitted inside carries the four keys.
  * `log_coord(log, event, *, row, field)` — helper for coordinate-only
    (coordinate-only references — row/field — never the amount itself).

Why `merge_contextvars` is load-bearing: structlog's contextvars live
in Python's own `contextvars.ContextVar`, which means the values bound
inside a `bind_context(...)` block flow across `await` boundaries and
into `asyncio.create_task` children correctly. Using the non-contextvar
bind path (`log.bind(...)`) would NOT propagate to nested async work
(e.g. the heartbeat loop), which would silently drop the four keys on
DB-heartbeat log lines.

Raw RUTs are NOT masked. The `supplier_rut` key carries its raw value (e.g.
`"11111111-1"`). Raw financial values follow the coordinate-only convention:
they do not go into log lines; the auditor read CLI is the canonical surface.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import structlog

# ---------------------------------------------------------------------------
# State — configure_structlog records the chosen renderer so the helpers
# can noop-reconfigure on subsequent calls.
# ---------------------------------------------------------------------------


_configured = False


def configure_structlog(
    *,
    force: bool = False,
    renderer: Callable[[dict[str, Any]], str] | None = None,
) -> None:
    """Configure structlog with the project's standard processor chain.

    Idempotent — subsequent calls are a no-op unless `force=True`. The
    default renderer is `ConsoleRenderer` in dev (`AUDIT_AGENTS_LOG_JSON`
    unset) and `JSONRenderer` in prod. Tests pass `renderer=<callable>`
    to drain records into a list they can assert on.
    """
    global _configured
    if _configured and not force:
        return

    # Contextvars merge FIRST so every downstream processor sees
    # job_id/worker_id/stage/supplier_rut. add_log_level + TimeStamper
    # run next so stable keys land on the event dict.
    chain: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
    ]

    if renderer is not None:
        chain.append(renderer)
    elif os.environ.get("AUDIT_AGENTS_LOG_JSON", "").lower() in {"1", "true", "yes"}:
        chain.append(structlog.processors.JSONRenderer())
    else:
        chain.append(structlog.dev.ConsoleRenderer(colors=False))

    structlog.configure(
        processors=chain,
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        cache_logger_on_first_use=False,
    )
    _configured = True


def get_logger(name: str) -> Any:
    """Return a bound structlog logger — configures on first call."""
    if not _configured:
        configure_structlog()
    return structlog.get_logger(name)


# ---------------------------------------------------------------------------
# bind_context — contextvars for the four standard log keys.
# ---------------------------------------------------------------------------


@contextmanager
def bind_context(
    *,
    job_id: int,
    worker_id: str,
    stage: str,
    supplier_rut: str,
) -> Iterator[None]:
    """Bind the four standard log keys for the duration of the block.

    Every record emitted inside carries `job_id`, `worker_id`, `stage`,
    `supplier_rut`. On exit, the contextvars are restored to their
    prior state via structlog's token-based un-bind — so nested
    `bind_context` blocks nest correctly.
    """
    tokens = structlog.contextvars.bind_contextvars(
        job_id=job_id,
        worker_id=worker_id,
        stage=stage,
        supplier_rut=supplier_rut,
    )
    try:
        yield
    finally:
        structlog.contextvars.reset_contextvars(**tokens)


# ---------------------------------------------------------------------------
# log_coord — coordinate-only helper.
# ---------------------------------------------------------------------------


_FORBIDDEN_VALUE_KEYS: frozenset[str] = frozenset(
    {
        # Raw financial amounts — coordinate-only convention.
        "amount_clp",
        "amount",
        "total_clp",
        "matched_clp",
        # Counterpart / vendor names — coordinate-only convention.
        "counterpart_name",
        "counterparty",
        "buyer_name",
        "supplier_name",
    }
)


def log_coord(
    log: Any,
    event: str,
    *,
    row: int | None = None,
    field: str | None = None,
    **other: Any,
) -> None:
    """Emit a coordinate-only log record.

    `row` is a row index (int) and `field` is the DB column name as a
    *reference* — the caller must NOT pass the raw value of that column
    (amount, counterpart name, etc.). If any key in `other` names a
    known forbidden value, raise `ValueError`.
    """
    for key in other:
        if key in _FORBIDDEN_VALUE_KEYS:
            raise ValueError(
                f"log_coord refuses raw-value key {key!r}; use row/field coordinate only (I7)"
            )
    payload: dict[str, Any] = dict(other)
    if row is not None:
        payload["row"] = row
    if field is not None:
        payload["field"] = field
    log.info(event, **payload)


__all__ = [
    "bind_context",
    "configure_structlog",
    "get_logger",
    "log_coord",
]
