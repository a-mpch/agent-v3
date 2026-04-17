"""`_rut_digits` helper — canonicalises any RUT shape to digits-only (RED).

Contract (auditors-reference alignment):

* Accepts every canonical-audit form: `NNNNNNNN-K`, `NN.NNN.NNN-K`,
  dash-free `NNNNNNNNK`, surrounding whitespace.
* Strips dots, dashes, whitespace, and a trailing DV letter `K`/`k`.
* Returns 7-9 ASCII digits - the body the real DeQuienes API expects in
  URL paths (9 digits for the 700M+ foreign-entity range).
* Rejects any residual non-digit with `InvalidRut`.

HIGH-1 regression battery — dash-free 9-digit input (the shape
`ministries.providers.rut` actually stores) must split at the last
character per dash-free parsing semantics, OR real API 404s silently.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from audit_agents.connectors.dequienes import _rut_digits
from audit_agents.guards import InvalidRut, normalize_rut, validate_rut

# ---------------------------------------------------------------------------
# Table-driven positive cases.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        # Canonical dashed forms.
        ("11111111-1", "11111111"),
        ("22222222-2", "22222222"),
        ("96786880-9", "96786880"),
        # 7-digit body (short RUT).
        ("7625147-9", "7625147"),
        # Dotted presentation.
        ("96.786.880-9", "96786880"),
        ("12.345.678-5", "12345678"),
        # Surrounding whitespace.
        ("  96786880-9  ", "96786880"),
        ("\t11111111-1\n", "11111111"),
        # DV letter K (valid modulo-11 result for some RUTs).
        ("24136492-K", "24136492"),
        ("24136492-k", "24136492"),
        # Dash-free from ministries.providers shape.
        ("79690660K", "79690660"),
        # Dash-free 9-digit input (real-data shape from
        # `ministries.providers.rut`). body=79690660, DV=1. The prior
        # implementation returned all 9 chars and the real API 404s on
        # "/entity/796906601". Expected: split at the last char.
        ("796906601", "79690660"),
        # HIGH-1: dashed 9-digit body + K DV (foreign entity, 700M+ range).
        # The body itself is already 9 digits; DV "K" must be stripped.
        ("700000001-K", "700000001"),
        # HIGH-1: dash-free lowercase k (already worked via the Kk set,
        # but no positive assertion existed).
        ("79690660k", "79690660"),
    ],
)
def test_rut_digits_positive(raw: str, expected: str) -> None:
    assert _rut_digits(raw) == expected


# ---------------------------------------------------------------------------
# Length invariant: output is 7..9 ASCII digits.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "11111111-1",  # 8-digit body
        "7625147-9",  # 7-digit body
        "12.345.678-5",
        "24136492-K",
    ],
)
def test_rut_digits_length_in_range(raw: str) -> None:
    out = _rut_digits(raw)
    assert 7 <= len(out) <= 9
    assert out.isdigit()
    assert out.isascii()


# ---------------------------------------------------------------------------
# Negative cases — must raise InvalidRut (from guards.py).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "",  # empty
        "abc",  # all non-digit
        "123",  # too short after strip
        "12345",  # still too short
        "1234567890-1",  # too long (10-digit body)
        "12345678-",  # DV missing (dash with nothing after)
        "12345678-Z",  # invalid DV letter (only K allowed)
        "not a rut at all",
    ],
)
def test_rut_digits_invalid_raises(raw: str) -> None:
    with pytest.raises(InvalidRut):
        _rut_digits(raw)


# ---------------------------------------------------------------------------
# HIGH-1 property: `_rut_digits` composed via `guards.validate_rut +
# normalize_rut + _rut_digits` must agree for every RUT the trust
# boundary accepts. Input = 7-8 digit body + computed DV (stored either
# dashed or dash-free). Output = 7-9 ASCII digits.
# ---------------------------------------------------------------------------


def _compute_dv(body: str) -> str:
    """Mirror of `guards._compute_dv` — needed to generate valid RUTs."""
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


@given(body=st.text(alphabet="0123456789", min_size=7, max_size=8))
def test_rut_digits_composes_with_guards_dashed(body: str) -> None:
    """Dashed canonical RUTs round-trip: _rut_digits(canonical) == body."""
    # Skip bodies starting with 0 — guards accept them but they're not
    # real-world RUTs; some stricter rules may reject them in future.
    if body.startswith("0"):
        return
    dv = _compute_dv(body)
    rut = f"{body}-{dv}"
    validate_rut(rut)  # precondition
    digits = _rut_digits(rut)
    assert digits == body
    assert 7 <= len(digits) <= 9
    assert digits.isascii() and digits.isdigit()
    # Compose: normalize_rut -> _rut_digits -> same body.
    assert _rut_digits(normalize_rut(rut)) == body


@given(body=st.text(alphabet="0123456789", min_size=7, max_size=8))
def test_rut_digits_composes_with_guards_dashfree(body: str) -> None:
    """Dash-free RUTs (ministries shape) — body+DV concatenation.

    Covers the real-data shape from `ministries.providers.rut`:
    stored as `"796906601"`, means `body=79690660`, `DV=1`.
    guards.validate_rut promotes dash-free input to dashed form; _rut_digits
    must produce the same body.
    """
    if body.startswith("0"):
        return
    dv = _compute_dv(body)
    dashfree = f"{body}{dv}"
    # Both forms must validate.
    validate_rut(dashfree)
    digits = _rut_digits(dashfree)
    assert digits == body
    assert 7 <= len(digits) <= 9
    assert digits.isascii() and digits.isdigit()
