"""Prompt-size discipline + pagination.

Real Chilecompra has 37M OC rows, 4M tenders. Top suppliers hit
10k+ orders per (supplier, year). Raw dumps into a Grok prompt
exceed context window, break the stage, and crash the drain.

Two mitigations land here:

1. `truncate_to_budget(items, budget_bytes=MAX_PROMPT_DATA_BYTES)` —
   serializes the running list and stops adding once the UTF-8 JSON
   goes over budget. Deterministic: caller pre-sorts by priority;
   the helper never re-orders. Returns `(fit_items, truncated_flag)`.

2. `ChilecompraRepo.get_provider_orders` grows a `suspicious_only:
   bool = True` knob.

Stage integration: `_stage_orders` pre-fetches through the toolbox's
chilecompra connector, pipes through
`truncate_to_budget`, and embeds `{"items": ..., "_truncated": ...,
"total_upstream": ...}` into the LLM prompt. The downstream LLM sees
the truncation flag and comments on partial views in its reasoning.

"""

from __future__ import annotations

import inspect
import json
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.types import Order

# ---------------------------------------------------------------------------
# 1. truncate_to_budget — empty list shortcut.
# ---------------------------------------------------------------------------


def test_truncate_empty_returns_empty_no_flag() -> None:
    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    items, truncated = truncate_to_budget([])
    assert items == []
    assert truncated is False


# ---------------------------------------------------------------------------
# 2. Fits under budget — nothing dropped, flag stays False.
# ---------------------------------------------------------------------------


def test_truncate_fits_under_budget_no_flag() -> None:
    from audit_agents.pipeline.prompt_discipline import (
        MAX_PROMPT_DATA_BYTES,
        truncate_to_budget,
    )

    small = [{"id": i, "name": f"row-{i}"} for i in range(10)]
    assert len(json.dumps(small).encode("utf-8")) < MAX_PROMPT_DATA_BYTES

    items, truncated = truncate_to_budget(small)
    assert items == small
    assert truncated is False


# ---------------------------------------------------------------------------
# 3. Drops tail that would blow the budget.
# ---------------------------------------------------------------------------


def test_truncate_drops_tail_over_budget() -> None:
    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    # Each item ~60 bytes serialized; 50 items ~3 KB; with budget=1 KB only
    # the first ~16 should fit.
    items_raw = [{"idx": i, "payload": "x" * 50} for i in range(50)]
    items, truncated = truncate_to_budget(items_raw, budget_bytes=1_000)

    assert truncated is True
    assert 0 < len(items) < len(items_raw)
    # Prefix must be preserved — caller pre-sorts by priority, helper
    # never reorders.
    assert items == items_raw[: len(items)]
    # Final payload must actually fit under budget.
    serialized = json.dumps(items, separators=(",", ":")).encode("utf-8")
    assert len(serialized) <= 1_000


# ---------------------------------------------------------------------------
# 4. Deterministic across multiple runs (same input -> same output).
# ---------------------------------------------------------------------------


def test_truncate_deterministic_across_runs() -> None:
    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    items_raw = [{"idx": i, "payload": "y" * 80} for i in range(200)]
    first_items, first_flag = truncate_to_budget(items_raw, budget_bytes=2_000)
    second_items, second_flag = truncate_to_budget(items_raw, budget_bytes=2_000)
    third_items, third_flag = truncate_to_budget(items_raw, budget_bytes=2_000)

    assert first_items == second_items == third_items
    assert first_flag == second_flag == third_flag
    # Byte-for-byte equality of the JSON encoding.
    assert json.dumps(first_items, separators=(",", ":")) == json.dumps(
        second_items, separators=(",", ":")
    )


# ---------------------------------------------------------------------------
# 5. Custom budget honoured.
# ---------------------------------------------------------------------------


def test_truncate_respects_custom_budget() -> None:
    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    # 5-char strings. With budget=100 bytes, very few fit.
    items_raw = ["abcde"] * 50
    items_small, flag_small = truncate_to_budget(items_raw, budget_bytes=100)
    items_big, flag_big = truncate_to_budget(items_raw, budget_bytes=100_000)

    assert flag_small is True
    assert len(items_small) < len(items_raw)

    assert flag_big is False
    assert items_big == items_raw


# ---------------------------------------------------------------------------
# 6. Pydantic model serialization uses `model_dump`.
# ---------------------------------------------------------------------------


def test_truncate_handles_pydantic_models() -> None:
    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    orders = [
        Order(
            order_id=f"OC-{i}",
            supplier_rut="11111111-1",
            supplier_name="Proveedor Demo",
            buyer_rut="61000000-0",
            buyer_name="MINSAL",
            amount_clp=1_000_000 + i,
            fiscal_year=2025,
        )
        for i in range(5)
    ]

    # Budget large enough to include all 5 (should be comfortably under 2 KB).
    items, truncated = truncate_to_budget(orders, budget_bytes=5_000)
    assert truncated is False
    assert len(items) == 5
    assert items == orders  # returned items preserve original object identity

    # Tight budget: should truncate.
    items_tight, truncated_tight = truncate_to_budget(orders, budget_bytes=300)
    assert truncated_tight is True
    assert len(items_tight) < 5
    # The helper's internal serialization must succeed (no "not JSON
    # serializable" error from naked Pydantic instances).
    dumped = json.dumps(
        [x.model_dump() for x in items_tight],
        separators=(",", ":"),
    )
    assert len(dumped.encode("utf-8")) <= 300


# ---------------------------------------------------------------------------
# 7. Decimal fields are serialised as strings (no float-precision loss).
# ---------------------------------------------------------------------------


def test_truncate_handles_decimal() -> None:
    from audit_agents.pipeline.prompt_discipline import truncate_to_budget

    items_raw = [{"amount": Decimal("123456789.12"), "idx": i} for i in range(3)]
    items, truncated = truncate_to_budget(items_raw, budget_bytes=10_000)
    assert truncated is False
    assert items == items_raw
    # A tight budget that forces serialization to exercise the Decimal
    # default encoder.
    items_tight, truncated_tight = truncate_to_budget(items_raw, budget_bytes=35)
    assert truncated_tight is True
    assert len(items_tight) < len(items_raw)


# ---------------------------------------------------------------------------
# 8. Stage integration — _stage_orders emits _truncated flag on oversize.
# ---------------------------------------------------------------------------


async def test_stage_orders_emits_truncated_flag_on_oversize() -> None:
    """Mock toolbox.chilecompra returns 1000 large orders; stage truncates."""
    from types import SimpleNamespace

    from audit_agents.pipeline.runner import _stage_orders
    from audit_agents.schemas import OrderAnalysis, ProviderJob

    big_orders = [
        Order(
            order_id=f"OC-{i:05d}",
            supplier_rut="11111111-1",
            supplier_name="Salud y Vida S.A.",
            buyer_rut="61000000-0",
            buyer_name="MINSAL",
            # Pad the buyer_name and supplier_name via amount variation +
            # long order_id to push total serialized size past 20 KB.
            amount_clp=100_000_000 + i,
            fiscal_year=2025,
        )
        for i in range(1_000)
    ]

    chilecompra_mock = SimpleNamespace(
        get_provider_orders=AsyncMock(return_value=big_orders),
    )
    toolbox = SimpleNamespace(chilecompra=chilecompra_mock)

    # Capture the prompt handed to run_agent.
    captured: dict[str, Any] = {}

    class _FakeRes:
        def __init__(self) -> None:
            self.final_output = OrderAnalysis(
                supplier_rut="11111111-1",
                fiscal_year=2025,
                total_orders_reviewed=10,
                flagged=[],
            )

    async def _run(agent: Any, prompt: str, **_kwargs: Any) -> Any:
        captured["prompt"] = prompt
        captured["agent_name"] = agent.name
        return _FakeRes()

    # Build a fake in-memory checkpoint store so _stage_orders doesn't
    # need a real asyncpg connection.
    class _FakeConn:
        def __init__(self) -> None:
            self.rows: dict[tuple[int, str], tuple[str, Decimal]] = {}

        async def fetchrow(self, _sql: str, *args: Any) -> Any:
            key = (args[0], args[1])
            if key not in self.rows:
                return None
            output_json, dollars = self.rows[key]
            return {"output_json": output_json, "dollars": dollars}

        async def execute(self, _sql: str, *args: Any) -> Any:
            # args: (job_id, stage_name, output_json, dollars)
            key = (args[0], args[1])
            self.rows[key] = (args[2], args[3])

    job = ProviderJob(
        job_id=777,
        supplier_rut="11111111-1",
        fiscal_year=2025,
        audit_run_id=__import__("uuid").uuid4(),
        priority=5,
    )
    await _stage_orders(
        db=_FakeConn(),
        job=job,
        toolbox=toolbox,
        run_agent=_run,
        dollars_accumulator=lambda _d: None,
    )

    assert "prompt" in captured, "run_agent was never called"
    prompt = captured["prompt"]
    # Marker must be present (Python/JSON bools collide — strip case).
    assert '"_truncated": true' in prompt or '"_truncated":true' in prompt, (
        f"expected truncation flag in prompt, got:\n{prompt[:500]}"
    )
    # total_upstream reflects the pre-truncation count.
    assert '"total_upstream": 1000' in prompt or '"total_upstream":1000' in prompt, (
        f"expected total_upstream=1000 in prompt, got:\n{prompt[:500]}"
    )


# ---------------------------------------------------------------------------
# 9. Stage integration — small data passes through without the flag.
# ---------------------------------------------------------------------------


async def test_stage_orders_passes_all_items_when_small() -> None:
    from types import SimpleNamespace

    from audit_agents.pipeline.runner import _stage_orders
    from audit_agents.schemas import OrderAnalysis, ProviderJob

    small_orders = [
        Order(
            order_id=f"OC-{i}",
            supplier_rut="11111111-1",
            supplier_name="X",
            buyer_rut="61000000-0",
            buyer_name="Y",
            amount_clp=100,
            fiscal_year=2025,
        )
        for i in range(5)
    ]

    chilecompra_mock = SimpleNamespace(
        get_provider_orders=AsyncMock(return_value=small_orders),
    )
    toolbox = SimpleNamespace(chilecompra=chilecompra_mock)

    captured: dict[str, Any] = {}

    class _FakeRes:
        def __init__(self) -> None:
            self.final_output = OrderAnalysis(
                supplier_rut="11111111-1",
                fiscal_year=2025,
                total_orders_reviewed=5,
                flagged=[],
            )

    async def _run(agent: Any, prompt: str, **_kwargs: Any) -> Any:
        captured["prompt"] = prompt
        return _FakeRes()

    class _FakeConn:
        async def fetchrow(self, _sql: str, *_args: Any) -> Any:
            return None

        async def execute(self, _sql: str, *_args: Any) -> Any:
            return None

    job = ProviderJob(
        job_id=778,
        supplier_rut="11111111-1",
        fiscal_year=2025,
        audit_run_id=__import__("uuid").uuid4(),
        priority=5,
    )
    await _stage_orders(
        db=_FakeConn(),
        job=job,
        toolbox=toolbox,
        run_agent=_run,
        dollars_accumulator=lambda _d: None,
    )

    prompt = captured["prompt"]
    assert '"_truncated": false' in prompt or '"_truncated":false' in prompt, (
        f"expected _truncated=false for small payload, got:\n{prompt[:500]}"
    )
    assert '"total_upstream": 5' in prompt or '"total_upstream":5' in prompt


# ---------------------------------------------------------------------------
# 10. Default budget constant is 20_000 bytes.
# ---------------------------------------------------------------------------


def test_constant_default_is_20000_bytes() -> None:
    from audit_agents.pipeline.prompt_discipline import MAX_PROMPT_DATA_BYTES

    assert MAX_PROMPT_DATA_BYTES == 20_000


# ---------------------------------------------------------------------------
# 11. Fallback suspicious-amount threshold is 20_000_000 CLP (~650 UTM).
# ---------------------------------------------------------------------------


def test_suspicious_amount_min_default_is_20m_clp() -> None:
    from audit_agents.pipeline.prompt_discipline import SUSPICIOUS_AMOUNT_MIN_CLP

    assert SUSPICIOUS_AMOUNT_MIN_CLP == 20_000_000


# ---------------------------------------------------------------------------
# 12. ChilecompraRepo.get_provider_orders grows `suspicious_only=True` kw.
# ---------------------------------------------------------------------------


def test_chilecompra_get_provider_orders_signature_accepts_suspicious_only() -> None:
    sig = inspect.signature(ChilecompraRepo.get_provider_orders)
    assert "suspicious_only" in sig.parameters, (
        f"expected suspicious_only param, got {list(sig.parameters)}"
    )
    param = sig.parameters["suspicious_only"]
    assert param.default is True, (
        f"suspicious_only default should be True (suspicious-only by default), "
        f"got {param.default!r}"
    )
