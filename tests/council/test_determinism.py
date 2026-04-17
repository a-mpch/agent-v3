"""Council aggregation is deterministic.

`statistics.median_low` forces a deterministic tie-break (lower value
wins on even-count pools), so repeated aggregation over the same input
must always yield the same verdict *and* the same ordered opinion list.
Five consecutive runs with identical inputs are asserted equal.
"""

from __future__ import annotations

from audit_agents.schemas import CouncilOpinion, Severity

_PERSONAS = ("contrarian", "multiperspective", "strategic")
_PERSONA_NAMES = {
    "contrarian": "Johannes",
    "multiperspective": "Alex Rivera",
    "strategic": "Ava Sterling",
}


def _opinion(personality: str, round_: int, severity: Severity, reasoning: str) -> CouncilOpinion:
    return CouncilOpinion(
        personality=personality,  # type: ignore[arg-type]
        persona_name=_PERSONA_NAMES[personality],
        model="litellm/xai/grok-4.20-reasoning",
        round=round_,
        severity=severity,
        reasoning=reasoning,
    )


def test_aggregate_round2_is_deterministic_across_five_runs() -> None:
    """Same three round-2 opinions → same verdict every time."""
    from audit_agents.council.runner import aggregate_round2

    r2 = [
        _opinion("contrarian", 2, Severity.HIGH, "high because X"),
        _opinion("multiperspective", 2, Severity.MEDIUM, "medium because Y"),
        _opinion("strategic", 2, Severity.HIGH, "high because Z"),
    ]
    verdicts = [aggregate_round2(r2) for _ in range(5)]
    assert len(set(verdicts)) == 1
    assert verdicts[0] == Severity.HIGH


def test_build_verdict_preserves_canonical_opinion_order() -> None:
    """`build_verdict` orders opinions by (round, personality) every run."""
    from audit_agents.council.runner import build_verdict

    r1 = [
        _opinion("strategic", 1, Severity.LOW, "s1"),
        _opinion("contrarian", 1, Severity.MEDIUM, "c1"),
        _opinion("multiperspective", 1, Severity.HIGH, "m1"),
    ]
    r2 = [
        _opinion("strategic", 2, Severity.HIGH, "s2"),
        _opinion("contrarian", 2, Severity.MEDIUM, "c2"),
        _opinion("multiperspective", 2, Severity.HIGH, "m2"),
    ]

    ordered_ids = []
    for _ in range(5):
        verdict = build_verdict(r1_opinions=r1, r2_opinions=r2)
        assert len(verdict.opinions) == 6
        ids = [(o.round, o.personality) for o in verdict.opinions]
        ordered_ids.append(tuple(ids))

    # Every run produced the identical tuple — no insertion-order drift.
    assert len(set(ordered_ids)) == 1
    # Canonical order: round-1 then round-2; within each round, alphabetical
    # personality ordering (contrarian < multiperspective < strategic).
    assert ordered_ids[0] == (
        (1, "contrarian"),
        (1, "multiperspective"),
        (1, "strategic"),
        (2, "contrarian"),
        (2, "multiperspective"),
        (2, "strategic"),
    )


def test_full_verdict_is_deterministic_across_five_runs() -> None:
    """Verdict.aggregate_severity stable across repeated aggregation."""
    from audit_agents.council.runner import build_verdict

    r1 = [
        _opinion("contrarian", 1, Severity.LOW, "c1"),
        _opinion("multiperspective", 1, Severity.MEDIUM, "m1"),
        _opinion("strategic", 1, Severity.HIGH, "s1"),
    ]
    r2 = [
        _opinion("contrarian", 2, Severity.MEDIUM, "c2"),
        _opinion("multiperspective", 2, Severity.MEDIUM, "m2"),
        _opinion("strategic", 2, Severity.HIGH, "s2"),
    ]
    aggregates = [
        build_verdict(r1_opinions=r1, r2_opinions=r2).aggregate_severity for _ in range(5)
    ]
    assert len(set(aggregates)) == 1
    assert aggregates[0] == Severity.MEDIUM
