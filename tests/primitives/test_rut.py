"""RUT helper tests.

The policy requires raw RUTs throughout the trust boundary,
normalised to canonical form (digits-dash-UPPERCASE_DV, no thousand
separators, no whitespace) for logging and joining.

`validate_rut` enforces the Chilean modulo-11 check digit; `normalize_rut`
strips presentation formatting. Both are cheap pure functions — no I/O,
no globals — so we lean heavily on unit coverage here and on Hypothesis
in `test_rut_property.py`.

Valid fixtures used throughout: the synthetic `11.111.111-1` family
(compensating controls — synthetic RUTs only in CI artefacts).
Verified DVs:
  - 11111111  -> 1
  - 22222222  -> 2
  - 33333333  -> 3
  - 12345678  -> 5
  - 7654321   -> 6   (7-digit RUT — legal; minimum body length)
"""

from __future__ import annotations

import pytest

from audit_agents.guards import InvalidRut, normalize_rut, validate_rut

# -----------------------------------------------------------------------------
# validate_rut — accepting path.
# -----------------------------------------------------------------------------


def test_validate_accepts_canonical() -> None:
    validate_rut("12345678-5")


def test_validate_accepts_with_dots() -> None:
    validate_rut("12.345.678-5")


def test_validate_accepts_synthetic_family() -> None:
    validate_rut("11.111.111-1")
    validate_rut("22.222.222-2")
    validate_rut("33.333.333-3")


def test_validate_accepts_seven_digit_body() -> None:
    # 7 digits is the documented minimum body length.
    validate_rut("7654321-6")


def test_validate_accepts_nine_digit_body() -> None:
    # 9 digits is the documented maximum body length (RUTs that start with
    # a leading digit — e.g. certain corporations).
    # DV for body 123456789: digits r-to-l 9,8,7,6,5,4,3,2,1 with
    # weights 2,3,4,5,6,7,2,3,4 -> 18,24,28,30,30,28,6,6,4 -> sum 174;
    # 174 mod 11 = 9; 11 - 9 = 2. So 123456789-2 is valid.
    validate_rut("123456789-2")


def test_validate_accepts_lowercase_k() -> None:
    """Per SPEC 7.7 policy: lowercase k accepted on input; output uppercased.

    To get DV=K we need sum%11 = 1 (because 11-1=10=K). Body 1000005:
    digits r-to-l 5,0,0,0,0,0,1 with weights 2,3,4,5,6,7,2 yields
    5*2 + 0 + 0 + 0 + 0 + 0 + 1*2 = 12; 12 mod 11 = 1; 11 - 1 = 10 = K.
    So 1000005-K is a valid 7-digit-body RUT.
    """
    validate_rut("1000005-K")
    validate_rut("1000005-k")  # lowercase also accepted


def test_validate_accepts_whitespace_trimming() -> None:
    """Leading/trailing whitespace is tolerated (pasted-from-PDF habit)."""
    validate_rut(" 12345678-5 ")


# -----------------------------------------------------------------------------
# validate_rut — rejecting path.
# -----------------------------------------------------------------------------


def test_validate_rejects_missing_dash_with_invalid_dv() -> None:
    """Dash-free is accepted for real data — but only if DV still checks.

    ``123456780`` has body ``12345678`` with DV=5, not 0. Even though the
    dash is absent, the check-digit algorithm must still catch the
    mismatch. ``123456785`` (dash-free form of the valid RUT
    ``12345678-5``) is now an accepted presentation; see
    ``tests/primitives/test_rut_dashfree.py`` for the positive case.
    """
    with pytest.raises(InvalidRut):
        validate_rut("123456780")


def test_validate_rejects_wrong_dv() -> None:
    # Body 12345678 has DV=5; assert 9 fails.
    with pytest.raises(InvalidRut):
        validate_rut("12345678-9")


def test_validate_rejects_too_short() -> None:
    # 6-digit body < 7 minimum.
    with pytest.raises(InvalidRut):
        validate_rut("123456-3")


def test_validate_rejects_too_long() -> None:
    # 10-digit body > 9 maximum.
    with pytest.raises(InvalidRut):
        validate_rut("1234567890-1")


def test_validate_rejects_empty() -> None:
    with pytest.raises(InvalidRut):
        validate_rut("")


def test_validate_rejects_non_digit_body() -> None:
    with pytest.raises(InvalidRut):
        validate_rut("1234ABCD-5")


def test_validate_rejects_bad_dv_character() -> None:
    # Only 0-9 and K/k are legal DVs.
    with pytest.raises(InvalidRut):
        validate_rut("12345678-Z")


def test_validate_rejects_multiple_dashes() -> None:
    with pytest.raises(InvalidRut):
        validate_rut("12-345678-5")


def test_validate_rejects_none_like() -> None:
    with pytest.raises(InvalidRut):
        validate_rut("null")


# -----------------------------------------------------------------------------
# normalize_rut.
# -----------------------------------------------------------------------------


def test_normalize_strips_dots() -> None:
    assert normalize_rut("12.345.678-5") == "12345678-5"


def test_normalize_strips_whitespace() -> None:
    assert normalize_rut(" 12345678-5 ") == "12345678-5"


def test_normalize_uppercases_k() -> None:
    assert normalize_rut("1000005-k") == "1000005-K"


def test_normalize_strips_dots_spaces_uppercases_dv() -> None:
    # Full mixture: spaces + dots + lowercase k.
    assert normalize_rut(" 1.000.005-k ") == "1000005-K"


def test_normalize_idempotent_on_canonical_input() -> None:
    assert normalize_rut("12345678-5") == "12345678-5"


def test_normalize_various_forms_converge() -> None:
    """Every presentation of the same logical RUT collapses to one string."""
    canonical = normalize_rut("12345678-5")
    assert canonical == normalize_rut("12.345.678-5")
    assert canonical == normalize_rut(" 12.345.678-5 ")
    assert canonical == normalize_rut("12.345.678-5\n")


def test_normalize_rejects_invalid() -> None:
    """`normalize_rut` does not silently pass invalid input through."""
    with pytest.raises(InvalidRut):
        normalize_rut("12345678-9")  # wrong DV


# -----------------------------------------------------------------------------
# InvalidRut is a ValueError subclass and fits the existing taxonomy.
# -----------------------------------------------------------------------------


def test_invalid_rut_is_valueerror_subclass() -> None:
    assert issubclass(InvalidRut, ValueError)


# -----------------------------------------------------------------------------
# RUT parser must NFKC-normalise input and hard-restrict the body/DV
# alphabet to ASCII. Pre-fix ``str.isdigit()`` accepted full-width digits
# (U+FF10-FF19) and the canonical output contained full-width chars that
# wouldn't match upstream ASCII-stored RUTs. Post-fix NFKC folds the
# common case (full-width → ASCII) so presentation variants round-trip;
# a genuinely non-ASCII digit script (e.g. Arabic-Indic) that NFKC
# doesn't fold hits the ASCII gate and raises.
# -----------------------------------------------------------------------------


def test_validate_accepts_full_width_digits_via_nfkc_folding() -> None:
    """Full-width digits NFKC-fold to ASCII so the RUT still validates.

    ``11111111-1`` with full-width digits should parse because NFKC
    converts U+FF11 to U+0031 before the ASCII gate runs. The canonical
    output must be all ASCII — proving the fold ran.
    """
    full_width_body_and_dv = "\uff11\uff11\uff11\uff11\uff11\uff11\uff11\uff11-\uff11"
    # Canonical form is ASCII — no full-width characters survive.
    out = normalize_rut(full_width_body_and_dv)
    assert out == "11111111-1"
    assert out.isascii()


def test_validate_rejects_arabic_indic_digits() -> None:
    """Arabic-Indic digits (U+0660-0669) are NOT folded by NFKC.

    They still satisfy ``str.isdigit()`` (Unicode category Nd), so the
    pre-fix parser would have accepted them and emitted canonical
    output containing Arabic-Indic characters — no match against an
    ASCII-stored upstream RUT. The post-fix ASCII gate rejects them.
    """
    # U+0661 is Arabic-Indic "1". 8 of them + dash + U+0661 as DV.
    arabic_indic = "\u0661" * 8 + "-\u0661"
    with pytest.raises(InvalidRut):
        validate_rut(arabic_indic)


def test_normalize_accepts_nfkc_variants_of_whitespace_and_dots() -> None:
    """NFKC normalisation of formatting chars should still yield canonical.

    Full-width dots (``\uff0e``) and punctuation spaces should
    normalise to ASCII via NFKC so presentation variants still parse.
    """
    # U+FF0E is full-width dot; should NFKC to ``.``.
    assert normalize_rut("12\uff0e345\uff0e678-5") == "12345678-5"
