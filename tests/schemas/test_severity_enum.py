"""`Severity` is a `StrEnum` with exactly six values.

The council aggregator's `_ORDINAL` lookup and the audit_results
CHECK constraint both reference these strings literally:

    CHECK (aggregate_severity IN ('NONE','LOW','MEDIUM','HIGH','CRITICAL','UNDETERMINED'))

Any drift (rename, reorder, missing value) breaks either the aggregation
or the table insert. These tests pin both the membership and — because
the ordinal table depends on declaration order — the declaration order
of the non-UNDETERMINED values.
"""

from __future__ import annotations

import pytest

EXPECTED_VALUES = ("NONE", "LOW", "MEDIUM", "HIGH", "CRITICAL", "UNDETERMINED")


def test_severity_is_strenum() -> None:
    from audit_agents.schemas import Severity

    # StrEnum ⇒ every member is a str subclass and its value equals its name.
    for member in Severity:
        assert isinstance(member, str)


def test_severity_has_exact_six_values() -> None:
    from audit_agents.schemas import Severity

    assert {m.value for m in Severity} == set(EXPECTED_VALUES)
    assert len(list(Severity)) == 6


def test_severity_declaration_order() -> None:
    """Critical-floor ordering depends on the 0→4 ordinal mapping."""
    from audit_agents.schemas import Severity

    declared = [m.value for m in Severity]
    # NONE..CRITICAL in ascending severity; UNDETERMINED is a non-vote sentinel.
    assert declared[:5] == list(EXPECTED_VALUES[:5])
    assert "UNDETERMINED" in declared


def test_severity_lookup_by_value() -> None:
    from audit_agents.schemas import Severity

    assert Severity("CRITICAL") is Severity.CRITICAL
    assert Severity("NONE") is Severity.NONE
    assert Severity.UNDETERMINED.value == "UNDETERMINED"


def test_severity_rejects_unknown_value() -> None:
    from audit_agents.schemas import Severity

    with pytest.raises(ValueError):
        Severity("EXTREME")
