"""Council orchestrator — 3 personas x 2 rounds with median aggregation.

Each persona runs in parallel for both rounds. Round 2 receives the original
evidence bundle verbatim (cache-friendly) plus a round-1 transcript.
Aggregation uses only the round-2 opinions, maps Severity to ordinal, applies
`statistics.median_low` for deterministic tie-breaks, then floors to HIGH if
any round-2 opinion is CRITICAL.

JSON-mode failure path: a persona whose output cannot be parsed gets ONE
structured retry. A second failure captures an `UNDETERMINED` opinion with the
raw text in `dissent_summary`.

Agents have zero tools. The orchestrator itself is a Python coroutine; it is
not an LLM.
"""

from __future__ import annotations

import asyncio
import json
import statistics
from typing import Any, Protocol

from audit_agents.schemas import (
    CouncilOpinion,
    CouncilVerdict,
    OrderAnalysis,
    ProviderMeta,
    Severity,
    TransferReport,
    UboReport,
)

# ---------------------------------------------------------------------------
# Canonical ordinals. Declaration order matches Severity ladder.
# ---------------------------------------------------------------------------

_ORDINAL: dict[Severity, int] = {
    Severity.NONE: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}
_INV: dict[int, Severity] = {v: k for k, v in _ORDINAL.items()}

PERSONAS: tuple[str, ...] = ("contrarian", "multiperspective", "strategic")
PERSONA_NAMES: dict[str, str] = {
    "contrarian": "Johannes",
    "multiperspective": "Alex Rivera",
    "strategic": "Ava Sterling",
}

AGGREGATION_RULE = "median_of_round_2_with_critical_floor"


# ---------------------------------------------------------------------------
# Protocol for the injected agent runner. Tests pass a fake; production
# passes a thin wrapper around `agents.Runner.run`.
# ---------------------------------------------------------------------------


class RunAgentCallable(Protocol):
    """Duck-type protocol matching `agents.Runner.run`-style callables."""

    async def __call__(self, agent: Any, prompt: str, **kwargs: Any) -> Any:  # pragma: no cover
        ...


# ---------------------------------------------------------------------------
# Round-1 payload.
# ---------------------------------------------------------------------------


def build_round1_payload(
    provider_meta: ProviderMeta,
    orders: OrderAnalysis,
    ubo: UboReport,
    transfers: TransferReport,
) -> str:
    """Canonical JSON bundle passed to every persona in round 1."""
    bundle = {
        "provider": provider_meta.model_dump(mode="json"),
        "order_analysis": orders.model_dump(mode="json"),
        "ubo_report": ubo.model_dump(mode="json"),
        "transfer_report": transfers.model_dump(mode="json"),
        "instruction": (
            "Rate this supplier's severity (NONE|LOW|MEDIUM|HIGH|CRITICAL) "
            "from your persona's angle. Return JSON matching CouncilOpinion. "
            "Set round=1."
        ),
    }
    return json.dumps(bundle, sort_keys=True, separators=(",", ":"))


def build_round2_prompt(
    payload_r1: str,
    r1_by_personality: dict[str, CouncilOpinion],
    self_personality: str,
) -> str:
    """Round-2 prompt: verbatim round-1 bundle + round-1 transcript."""
    transcript = (
        f"\n\nRound 1 produced these opinions:\n"
        f"- Johannes (Contrarian):     {r1_by_personality['contrarian'].severity} — "
        f"{r1_by_personality['contrarian'].reasoning}\n"
        f"- Alex Rivera (Multi-Persp): {r1_by_personality['multiperspective'].severity} — "
        f"{r1_by_personality['multiperspective'].reasoning}\n"
        f"- Ava Sterling (Strategic):  {r1_by_personality['strategic'].severity} — "
        f"{r1_by_personality['strategic'].reasoning}\n"
        f"\nYour own round-1 opinion was: "
        f"{r1_by_personality[self_personality].severity} — "
        f"{r1_by_personality[self_personality].reasoning}\n"
        f"\nYou may revise, hold, or dissent. If you dissent from the emerging "
        f"consensus, make the strongest case for why. Return JSON matching "
        f"CouncilOpinion with round=2."
    )
    return payload_r1 + transcript


# ---------------------------------------------------------------------------
# Per-persona call with one structured retry on JSON-mode failure.
# ---------------------------------------------------------------------------


async def _run_one(
    run_agent: RunAgentCallable,
    agent: Any,
    prompt: str,
    personality: str,
    rnd: int,
    *,
    parse_error_types: tuple[type[BaseException], ...],
    resolved_model: str,
) -> CouncilOpinion:
    """Run one persona. On parse failure: one terse-retry, then UNDETERMINED."""
    attempts = 2
    last_err: BaseException | None = None
    for attempt in range(attempts):
        try:
            retry_suffix = (
                "\n\nYour last reply did not match schema CouncilOpinion. "
                "Return JSON only matching the CouncilOpinion schema — no prose."
                if attempt > 0
                else ""
            )
            res = await run_agent(agent, prompt + retry_suffix)
            op: CouncilOpinion = res.final_output
            # Normalise the fields the agent may have forgotten to set so the
            # aggregator and JSONB persistence see a stable shape.
            return op.model_copy(
                update={
                    "personality": personality,
                    "persona_name": PERSONA_NAMES[personality],
                    "round": rnd,
                }
            )
        except parse_error_types as exc:
            last_err = exc
            continue

    # Both attempts failed — emit an UNDETERMINED opinion.
    return CouncilOpinion(
        personality=personality,  # type: ignore[arg-type]
        persona_name=PERSONA_NAMES[personality],
        model=resolved_model,
        round=rnd,
        severity=Severity.UNDETERMINED,
        reasoning="Schema validation failed twice; opinion captured as text.",
        dissent_summary=(
            "json_parse_error: " + (str(last_err) if last_err is not None else "unknown")
        )[:2000],
    )


# ---------------------------------------------------------------------------
# Aggregation.
# ---------------------------------------------------------------------------


def aggregate_round2(r2_opinions: list[CouncilOpinion]) -> Severity:
    """Median-low of round-2 severities with critical floor.

    UNDETERMINED opinions drop out of the median pool. If fewer than 2
    valid round-2 opinions remain, the aggregate is UNDETERMINED.
    """
    valid = [o for o in r2_opinions if o.severity != Severity.UNDETERMINED]
    if len(valid) < 2:
        return Severity.UNDETERMINED
    ordinals = sorted(_ORDINAL[o.severity] for o in valid)
    med_ord = statistics.median_low(ordinals)
    aggregate = _INV[med_ord]
    if (
        any(o.severity == Severity.CRITICAL for o in valid)
        and _ORDINAL[aggregate] < _ORDINAL[Severity.HIGH]
    ):
        aggregate = Severity.HIGH
    return aggregate


def build_verdict(
    *,
    r1_opinions: list[CouncilOpinion],
    r2_opinions: list[CouncilOpinion],
) -> CouncilVerdict:
    """Assemble the canonical `CouncilVerdict` from the two rounds."""
    all_ops = sorted(r1_opinions + r2_opinions, key=lambda o: (o.round, o.personality))
    aggregate = aggregate_round2(r2_opinions)
    return CouncilVerdict(
        opinions=all_ops,
        aggregate_severity=aggregate,
        aggregation_rule=AGGREGATION_RULE,
    )


# ---------------------------------------------------------------------------
# Orchestrator entrypoint.
# ---------------------------------------------------------------------------


async def run_council(
    *,
    provider_meta: ProviderMeta,
    orders: OrderAnalysis,
    ubo: UboReport,
    transfers: TransferReport,
    personas: dict[str, Any],  # keys: "contrarian" / "multiperspective" / "strategic"
    run_agent: RunAgentCallable,
    parse_error_types: tuple[type[BaseException], ...] = (Exception,),
    resolved_model: str = "unknown",
) -> CouncilVerdict:
    """Fan-out both rounds in parallel, aggregate, return the canonical verdict."""
    payload_r1 = build_round1_payload(provider_meta, orders, ubo, transfers)

    r1_coros = [
        _run_one(
            run_agent,
            personas[p],
            payload_r1,
            p,
            1,
            parse_error_types=parse_error_types,
            resolved_model=resolved_model,
        )
        for p in PERSONAS
    ]
    r1_opinions = list(await asyncio.gather(*r1_coros))
    r1_by_personality: dict[str, CouncilOpinion] = {o.personality: o for o in r1_opinions}

    r2_coros = [
        _run_one(
            run_agent,
            personas[p],
            build_round2_prompt(payload_r1, r1_by_personality, p),
            p,
            2,
            parse_error_types=parse_error_types,
            resolved_model=resolved_model,
        )
        for p in PERSONAS
    ]
    r2_opinions = list(await asyncio.gather(*r2_coros))

    return build_verdict(r1_opinions=r1_opinions, r2_opinions=r2_opinions)


__all__ = [
    "AGGREGATION_RULE",
    "PERSONAS",
    "PERSONA_NAMES",
    "aggregate_round2",
    "build_round1_payload",
    "build_round2_prompt",
    "build_verdict",
    "run_council",
]
