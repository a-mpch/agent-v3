"""Council round-2 aggregation (median_low + critical floor).

Aggregate only the three round-2 opinions, map
severity -> ordinal (NONE=0..CRITICAL=4), take `statistics.median_low`
of the sorted ordinals, then apply the critical-floor rule — if any
round-2 opinion is CRITICAL, the aggregate is floored to at least HIGH.

UNDETERMINED round-2 opinions are dropped from the median pool; if fewer
than 2 valid round-2 opinions remain, the aggregate is UNDETERMINED.

We enumerate every 3-of-5 multiset of the five real severities (NONE,
LOW, MEDIUM, HIGH, CRITICAL) — 35 multisets total, a strict superset of
the documented "21 unique 3-of-5 combinations" shorthand — and assert the
canonical aggregation verdict for each one. We then cover the
UNDETERMINED drop-out variants (1, 2, and 3 UNDETERMINED) separately.
"""

from __future__ import annotations

import itertools
import statistics

import pytest

from audit_agents.schemas import CouncilOpinion, Severity

# ---------------------------------------------------------------------------
# Reference implementation — duplicated here so the test is an
# independent cross-check against any bug in the production aggregator.
# ---------------------------------------------------------------------------

_ORDINAL = {
    Severity.NONE: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}
_INV = {v: k for k, v in _ORDINAL.items()}
_REAL = [Severity.NONE, Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL]

_PERSONAS = ("contrarian", "multiperspective", "strategic")
_PERSONA_NAMES = {
    "contrarian": "Johannes",
    "multiperspective": "Alex Rivera",
    "strategic": "Ava Sterling",
}


def _expected_aggregate(severities: tuple[Severity, ...]) -> Severity:
    """Canonical aggregation."""
    valid = [s for s in severities if s != Severity.UNDETERMINED]
    if len(valid) < 2:
        return Severity.UNDETERMINED
    ordinals = sorted(_ORDINAL[s] for s in valid)
    med_ord = statistics.median_low(ordinals)
    aggregate = _INV[med_ord]
    if any(s == Severity.CRITICAL for s in valid) and _ORDINAL[aggregate] < _ORDINAL[Severity.HIGH]:
        aggregate = Severity.HIGH
    return aggregate


def _make_opinions(severities: tuple[Severity, ...]) -> list[CouncilOpinion]:
    """Build three round-2 opinions, one per persona, in PERSONAS order."""
    return [
        CouncilOpinion(
            personality=p,  # type: ignore[arg-type]
            persona_name=_PERSONA_NAMES[p],
            model="litellm/xai/grok-4.20-reasoning",
            round=2,
            severity=sev,
            reasoning=f"{p}:{sev}",
        )
        for p, sev in zip(_PERSONAS, severities, strict=True)
    ]


# ---------------------------------------------------------------------------
# The 3-of-5 enumeration. Multisets (order-independent combinations with
# repetition) of size 3 from the 5 real severities → (5+3-1 choose 3) = 35.
# Each multiset is asserted under the canonical mapping.
# ---------------------------------------------------------------------------


_THREE_OF_FIVE: list[tuple[Severity, Severity, Severity]] = list(
    itertools.combinations_with_replacement(_REAL, 3)
)


@pytest.mark.parametrize("severities", _THREE_OF_FIVE, ids=lambda s: "-".join(x.value for x in s))
def test_r2_three_of_five_matches_reference(
    severities: tuple[Severity, Severity, Severity],
) -> None:
    """Every 3-of-5 multiset yields the reference median+critical-floor verdict."""
    # Implementation under test lives in council/runner.py.
    from audit_agents.council.runner import aggregate_round2

    opinions = _make_opinions(severities)
    agg = aggregate_round2(opinions)
    assert agg == _expected_aggregate(severities), (
        f"severities={severities} expected={_expected_aggregate(severities)} got={agg}"
    )


# ---------------------------------------------------------------------------
# Hand-picked documented verdicts — these are
# the representative combinations. We assert
# the specific outcomes so any refactor of the reference function above is
# caught too.
# ---------------------------------------------------------------------------


_DOCUMENTED: list[tuple[tuple[Severity, ...], Severity]] = [
    # All-same: verdict equals the common value.
    ((Severity.NONE, Severity.NONE, Severity.NONE), Severity.NONE),
    ((Severity.LOW, Severity.LOW, Severity.LOW), Severity.LOW),
    ((Severity.MEDIUM, Severity.MEDIUM, Severity.MEDIUM), Severity.MEDIUM),
    ((Severity.HIGH, Severity.HIGH, Severity.HIGH), Severity.HIGH),
    ((Severity.CRITICAL, Severity.CRITICAL, Severity.CRITICAL), Severity.CRITICAL),
    # Two-of-a-kind: verdict is the repeated value (median over 3).
    ((Severity.NONE, Severity.NONE, Severity.LOW), Severity.NONE),
    ((Severity.LOW, Severity.MEDIUM, Severity.MEDIUM), Severity.MEDIUM),
    ((Severity.MEDIUM, Severity.HIGH, Severity.HIGH), Severity.HIGH),
    # Straddling triple: the middle value wins.
    ((Severity.NONE, Severity.LOW, Severity.MEDIUM), Severity.LOW),
    ((Severity.LOW, Severity.MEDIUM, Severity.HIGH), Severity.MEDIUM),
    ((Severity.NONE, Severity.MEDIUM, Severity.CRITICAL), Severity.HIGH),  # floor fires
    # Critical floor overriding a low median.
    ((Severity.NONE, Severity.NONE, Severity.CRITICAL), Severity.HIGH),
    ((Severity.NONE, Severity.LOW, Severity.CRITICAL), Severity.HIGH),
    ((Severity.LOW, Severity.LOW, Severity.CRITICAL), Severity.HIGH),
    ((Severity.LOW, Severity.MEDIUM, Severity.CRITICAL), Severity.HIGH),
    ((Severity.MEDIUM, Severity.MEDIUM, Severity.CRITICAL), Severity.HIGH),
    # Critical floor at the boundary — median HIGH stays HIGH.
    ((Severity.HIGH, Severity.HIGH, Severity.CRITICAL), Severity.HIGH),
    ((Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL), Severity.HIGH),
    # Two CRITICALs and a low — the floor still only raises to HIGH because
    # the median is MEDIUM (wait, median-low of [0,4,4] = 4). Verify.
    ((Severity.NONE, Severity.CRITICAL, Severity.CRITICAL), Severity.CRITICAL),
    ((Severity.LOW, Severity.CRITICAL, Severity.CRITICAL), Severity.CRITICAL),
    # median_low of [0, 4] when only 2 valid opinions: picks lower → NONE
    # (then critical floor → HIGH). Cover later in drop-out tests.
]


@pytest.mark.parametrize(
    "severities,expected",
    _DOCUMENTED,
    ids=["-".join(x.value for x in sevs) + "->" + exp.value for sevs, exp in _DOCUMENTED],
)
def test_r2_documented_outcomes(
    severities: tuple[Severity, ...],
    expected: Severity,
) -> None:
    from audit_agents.council.runner import aggregate_round2

    opinions = _make_opinions(severities)
    assert aggregate_round2(opinions) == expected


# ---------------------------------------------------------------------------
# UNDETERMINED drop-outs.
# ---------------------------------------------------------------------------


def test_one_undetermined_drops_out_median_over_two() -> None:
    """One UNDETERMINED + two valid → median_low over 2 ordinals."""
    from audit_agents.council.runner import aggregate_round2

    # [LOW, HIGH, UNDETERMINED] → median_low([1,3]) = 1 → LOW
    ops = _make_opinions((Severity.LOW, Severity.HIGH, Severity.UNDETERMINED))
    assert aggregate_round2(ops) == Severity.LOW

    # [MEDIUM, HIGH, UNDETERMINED] → median_low([2,3]) = 2 → MEDIUM
    ops = _make_opinions((Severity.MEDIUM, Severity.HIGH, Severity.UNDETERMINED))
    assert aggregate_round2(ops) == Severity.MEDIUM


def test_one_undetermined_plus_critical_still_hits_floor() -> None:
    """One UNDETERMINED + one CRITICAL + one LOW → median_low picks LOW, floor → HIGH."""
    from audit_agents.council.runner import aggregate_round2

    ops = _make_opinions((Severity.LOW, Severity.CRITICAL, Severity.UNDETERMINED))
    # valid = [LOW, CRITICAL]; ordinals = [1,4]; median_low = 1 (LOW); floor → HIGH.
    assert aggregate_round2(ops) == Severity.HIGH


def test_two_undetermined_yields_undetermined() -> None:
    """Fewer than 2 valid round-2 opinions ⇒ UNDETERMINED."""
    from audit_agents.council.runner import aggregate_round2

    ops = _make_opinions((Severity.HIGH, Severity.UNDETERMINED, Severity.UNDETERMINED))
    assert aggregate_round2(ops) == Severity.UNDETERMINED


def test_three_undetermined_yields_undetermined() -> None:
    from audit_agents.council.runner import aggregate_round2

    ops = _make_opinions((Severity.UNDETERMINED, Severity.UNDETERMINED, Severity.UNDETERMINED))
    assert aggregate_round2(ops) == Severity.UNDETERMINED
