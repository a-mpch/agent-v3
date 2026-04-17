"""Dash-free RUT normalisation.

Real ``ministries.providers.rut`` is stored without the canonical dash
(e.g. ``79690660K``). Joins and logs still require canonical form
and logs, so ``normalize_rut`` / ``validate_rut`` must accept the
dash-free presentation and emit the canonical dashed form.

These tests are ADDITIVE — existing tests in ``test_rut.py`` /
``test_rut_property.py`` stay green.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from audit_agents.guards import InvalidRut, normalize_rut, validate_rut


def _compute_dv(body: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(body)):
        weight = (i % 6) + 2
        total += int(ch) * weight
    rem = 11 - (total % 11)
    if rem == 11:
        return "0"
    if rem == 10:
        return "K"
    return str(rem)


# ---------------------------------------------------------------------------
# normalize_rut — dash-free accepts.
# ---------------------------------------------------------------------------


def test_normalize_rut_accepts_dashfree_digits_plus_dv() -> None:
    """``79690660K`` -> ``79690660-K`` (insert dash before last char)."""
    assert normalize_rut("79690660K") == "79690660-K"


def test_normalize_rut_accepts_dashfree_lowercase_k() -> None:
    assert normalize_rut("79690660k") == "79690660-K"


def test_normalize_rut_accepts_dashfree_with_dots() -> None:
    """Dots-plus-dash-free: ``79.690.660K`` -> ``79690660-K``."""
    assert normalize_rut("79.690.660K") == "79690660-K"


def test_normalize_rut_accepts_dashfree_numeric_dv() -> None:
    """Numeric DV also accepted without dash: ``123456785`` -> ``12345678-5``."""
    # 12345678 has DV=5 (documented in test_rut.py).
    assert normalize_rut("123456785") == "12345678-5"


def test_normalize_rut_accepts_dashfree_seven_digit_body() -> None:
    """7-digit body (minimum) + DV, dash-free: ``76543216`` -> ``7654321-6``."""
    # 7654321 has DV=6 (documented in test_rut.py).
    assert normalize_rut("76543216") == "7654321-6"


def test_normalize_rut_still_accepts_dashed() -> None:
    """Dashed canonical form is idempotent — additive change, not replacement."""
    assert normalize_rut("79690660-K") == "79690660-K"


def test_normalize_rut_dashfree_whitespace_tolerated() -> None:
    assert normalize_rut("  79690660K  ") == "79690660-K"


# ---------------------------------------------------------------------------
# normalize_rut — rejects.
# ---------------------------------------------------------------------------


def test_normalize_rut_still_rejects_invalid() -> None:
    """Non-digit body still invalid, dash-free or not."""
    with pytest.raises(InvalidRut):
        normalize_rut("ABCXYZ-9")


def test_normalize_rut_dashfree_rejects_wrong_dv() -> None:
    """``79690660X`` — wrong DV char class: X is not 0-9 or K."""
    with pytest.raises(InvalidRut):
        normalize_rut("79690660X")


def test_normalize_rut_dashfree_rejects_wrong_dv_digit() -> None:
    """``123456789`` has DV=2, not 9."""
    with pytest.raises(InvalidRut):
        normalize_rut("1234567899")  # body=123456789, DV=9 but real DV=2


def test_normalize_rut_dashfree_rejects_too_short() -> None:
    """6-digit body + DV == 7 chars, below the 7-digit-body minimum."""
    with pytest.raises(InvalidRut):
        normalize_rut("1234563")


def test_normalize_rut_dashfree_rejects_too_long() -> None:
    """10-digit body + DV == 11 chars, above the 9-digit-body maximum."""
    with pytest.raises(InvalidRut):
        normalize_rut("12345678901")


# ---------------------------------------------------------------------------
# validate_rut — dash-free accepts.
# ---------------------------------------------------------------------------


def test_validate_rut_dashfree_accepts() -> None:
    # Must not raise — 79690660 has DV=K (verified against live data).
    validate_rut("79690660K")


def test_validate_rut_dashfree_lowercase_k_accepts() -> None:
    validate_rut("79690660k")


def test_validate_rut_dashfree_numeric_dv_accepts() -> None:
    validate_rut("123456785")  # body=12345678, DV=5


# ---------------------------------------------------------------------------
# Property: every valid RUT presentation (dashed, dotted, dash-free, mixed)
# normalises to the same canonical string.
# ---------------------------------------------------------------------------


@st.composite
def _valid_rut_canonical(draw: st.DrawFn) -> str:
    body = draw(
        st.text(alphabet="0123456789", min_size=7, max_size=9).filter(
            lambda s: not s.startswith("0")
        )
    )
    return f"{body}-{_compute_dv(body)}"


@given(_valid_rut_canonical())
@settings(max_examples=300, deadline=None)
def test_dashfree_presentation_collapses_to_canonical(rut: str) -> None:
    """Dashed/dotted/dash-free/spaced all collapse to the same canonical form."""
    body, dv = rut.split("-", 1)
    canonical = f"{body}-{dv.upper()}"

    dashfree = f"{body}{dv}"  # e.g. "79690660K"
    dashfree_lower = dashfree.lower()  # only differs when dv==K
    padded = f"  {dashfree}  "

    assert normalize_rut(dashfree) == canonical
    assert normalize_rut(dashfree_lower) == canonical
    assert normalize_rut(padded) == canonical
