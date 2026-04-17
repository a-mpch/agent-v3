"""Pipeline stages prefer ``toolbox.facade`` when available.

The stage prompt builders (``_build_orders_prompt`` et al.) pre-fetch and
truncate upstream data. When the toolbox exposes a ``facade``, the stage calls the
facade (which branches on mode); otherwise it falls back to the legacy
``toolbox.chilecompra.get_provider_orders`` path so end-to-end tests that
pass a mock toolbox without a facade keep working.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

# ---------------------------------------------------------------------------
# Shared fakes.
# ---------------------------------------------------------------------------


class _FakeConn:
    async def fetchrow(self, _sql: str, *_args: Any) -> Any:
        return None

    async def execute(self, _sql: str, *_args: Any) -> Any:
        return None


async def _noop_run(agent: Any, prompt: str, **_kwargs: Any) -> Any:
    """Mock runner that captures the prompt into ``prompt.captured``."""
    from audit_agents.schemas import OrderAnalysis

    _noop_run.captured = prompt  # type: ignore[attr-defined]

    class _Res:
        final_output = OrderAnalysis(
            supplier_rut="11111111-1",
            fiscal_year=2025,
            total_orders_reviewed=0,
            flagged=[],
        )

    return _Res()


def _make_job() -> Any:
    from audit_agents.schemas import ProviderJob

    return ProviderJob(
        job_id=999,
        supplier_rut="11111111-1",
        fiscal_year=2025,
        audit_run_id=uuid.uuid4(),
        priority=5,
    )


# ---------------------------------------------------------------------------
# 1. Facade present → stage calls through the facade.
# ---------------------------------------------------------------------------


async def test_stage_orders_uses_facade_when_available() -> None:
    """When ``toolbox.facade`` exists the stage dispatches via the facade."""
    from audit_agents.pipeline.runner import _stage_orders

    facade = SimpleNamespace(
        get_provider_orders=AsyncMock(return_value=[]),
    )
    # The chilecompra path must NOT be called when the facade is present.
    chilecompra = SimpleNamespace(
        get_provider_orders=AsyncMock(return_value=["should-not-be-used"]),
    )
    toolbox = SimpleNamespace(
        chilecompra=chilecompra,
        facade=facade,
    )

    await _stage_orders(
        db=_FakeConn(),
        job=_make_job(),
        toolbox=toolbox,
        run_agent=_noop_run,
        dollars_accumulator=lambda _d: None,
    )

    facade.get_provider_orders.assert_awaited_once()
    chilecompra.get_provider_orders.assert_not_awaited()


# ---------------------------------------------------------------------------
# 2. No facade → stage falls back to the legacy chilecompra path.
# ---------------------------------------------------------------------------


async def test_stage_orders_falls_back_to_chilecompra_when_no_facade() -> None:
    """Toolboxes without ``facade`` keep working via the legacy chilecompra path.

    This is the backward-compatibility guardrail for Phase-6 end-to-end
    tests that construct ``SimpleNamespace(chilecompra=...)`` without a
    facade attribute.
    """
    from audit_agents.pipeline.runner import _stage_orders

    chilecompra = SimpleNamespace(
        get_provider_orders=AsyncMock(return_value=[]),
    )
    toolbox = SimpleNamespace(chilecompra=chilecompra)
    # Deliberately no `facade` attribute.
    assert not hasattr(toolbox, "facade")

    await _stage_orders(
        db=_FakeConn(),
        job=_make_job(),
        toolbox=toolbox,
        run_agent=_noop_run,
        dollars_accumulator=lambda _d: None,
    )

    chilecompra.get_provider_orders.assert_awaited_once()
