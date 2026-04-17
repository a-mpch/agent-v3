"""Input / output guardrails for agent and tool boundaries.

RUT validation and normalisation. RUTs are raw throughout the trust boundary
(no masking), but presentation-level formatting is stripped before they are
logged, hashed, or joined against upstream Postgres tables.

Implements the standard Chilean modulo-11 check-digit algorithm:

  1. NFKC-normalise + strip dots and surrounding whitespace.
  2. Split on the single `-` into body (7-9 ASCII digits) and check
     digit (one of 0-9, K, k — ASCII only).
  3. Traverse the body right-to-left; multiply each digit by a weight
     cycling through 2,3,4,5,6,7 (repeating from 2 after 7).
  4. `dv = 11 - (sum % 11)`; remap 11 -> "0", 10 -> "K".
  5. Compare case-insensitively against the supplied check digit.

A failing check at any stage raises `InvalidRut`, a `ValueError` subclass for
schema-validation-style errors at the tool boundary.

``str.isdigit()`` accepts Unicode full-width digits (U+FF10-FF19). The parser
NFKC-normalises input first (which folds full-width digits / punctuation to
ASCII) and then hard-restricts the body/DV alphabet to ASCII digits / ``K``.
A caller that passes genuinely non-ASCII-Unicode digits where NFKC doesn't fold
them gets a clear ``InvalidRut`` rather than a silent RUT-storage mismatch at
query time.
"""

from __future__ import annotations

import logging
import unicodedata

logger = logging.getLogger(__name__)

_MIN_BODY_LEN = 7
_MAX_BODY_LEN = 9

# Valid DV alphabet (uppercase). Used by the dash-free promotion in
# `_parse` — a trailing char in this set means "this is probably a
# dash-free RUT; slot a dash before the last character".
_DV_ALPHABET = frozenset("0123456789K")

# ASCII digit alphabet for the post-NFKC strictness check. A
# full-width digit that survived NFKC (rare; NFKC folds FF10-FF19 to
# 0030-0039 so this frozenset mostly guards against Arabic-Indic etc.)
# hits this gate and raises cleanly rather than passing ``isdigit``.
_ASCII_DIGITS = frozenset("0123456789")


class InvalidRut(ValueError):
    """Raised when a RUT string fails structural or check-digit validation.

    Tools that receive a `rut` argument call `validate_rut` early; the
    `failure_error_function` on each `@function_tool` surfaces a terse string
    back to the LLM.
    """


# -----------------------------------------------------------------------------
# Public API.
# -----------------------------------------------------------------------------


def validate_rut(rut: str) -> None:
    """Raise `InvalidRut` unless `rut` is a syntactically valid Chilean RUT.

    Accepts presentation variants (thousand-separator dots, surrounding
    whitespace, lowercase K). Returns `None` on success — callers that
    need the canonical form should use `normalize_rut` instead.
    """
    _parse(rut)  # discards the result; we only care about the side effect


def normalize_rut(rut: str) -> str:
    """Return the canonical form: digits-dash-UPPERCASE_DV, no separators.

    Also validates — an input that does not pass `validate_rut` raises
    `InvalidRut` rather than returning a malformed canonical string.

    Examples:
      normalize_rut("12.345.678-5")  -> "12345678-5"
      normalize_rut(" 1.000.005-k ") -> "1000005-K"
      normalize_rut("12345678-5\\n") -> "12345678-5"
    """
    body, dv = _parse(rut)
    return f"{body}-{dv}"


# -----------------------------------------------------------------------------
# Internals.
# -----------------------------------------------------------------------------


def _parse(rut: str) -> tuple[str, str]:
    """Return `(body, canonical_dv)` or raise `InvalidRut`.

    Centralises parsing so `validate_rut` and `normalize_rut` share a
    single implementation and cannot drift out of agreement.
    """
    if not isinstance(rut, str):  # defensive — tool args are typed str  # type: ignore[unreachable]
        raise InvalidRut(f"rut must be str, got {type(rut).__name__}")

    # NFKC-normalise first so full-width digits / punctuation fold
    # to their ASCII equivalents before any structural parsing. This
    # makes RUTs written with full-width dots (U+FF0E) parse correctly
    # while still letting the downstream ``isdigit`` + ASCII-gate
    # reject a genuinely non-ASCII body.
    rut = unicodedata.normalize("NFKC", rut)
    # Strip whitespace (leading/trailing; also strips \n\r\t) and thousand
    # separators. We do *not* collapse internal whitespace — "12 345 678-5"
    # stays invalid because the input shape is "wrong enough" to warrant
    # a rejection rather than a silent cleanup.
    stripped = rut.strip().replace(".", "")
    if not stripped:
        raise InvalidRut("rut is empty")

    # Accept dash-free presentation (e.g.
    # "79690660K") and promote to the canonical dashed form before the
    # single-dash invariant check below. Real `ministries.providers.rut`
    # is stored without a dash, so upstream callers would otherwise have
    # to pre-format every row. Detection rule: no dash present, last
    # character is 0-9 or K/k (the valid DV alphabet). Anything else
    # falls through to the single-dash check and is rejected with the
    # existing error message.
    #
    # Dash-free all-digit input is ambiguous: a 9-digit numeric
    # string could be either "body + DV" or a 9-digit body with the
    # next character missing. We split at the last char regardless
    # and let modulo-11 validate; if the split happens to validate,
    # emit a WARN log so operators can spot suspicious inputs in
    # logs (real RUTs entered dash-free by humans tend to drop the
    # dash; purely-numeric strings from a CSV column could equally
    # be a malformed RUT).
    if "-" not in stripped and stripped[-1:].upper() in _DV_ALPHABET:
        if stripped.isascii() and all(c in _ASCII_DIGITS for c in stripped):
            logger.warning(
                "rut.parse: ambiguous dash-free all-digit input split at last char",
                extra={"rut_length": len(stripped)},
            )
        stripped = f"{stripped[:-1]}-{stripped[-1]}"

    # Exactly one `-` separating body and DV.
    if stripped.count("-") != 1:
        raise InvalidRut(f"rut must contain exactly one '-': {rut!r}")

    body, dv_raw = stripped.split("-", 1)

    if not body:
        raise InvalidRut(f"rut has empty body: {rut!r}")
    if not (_MIN_BODY_LEN <= len(body) <= _MAX_BODY_LEN):
        raise InvalidRut(
            f"rut body must be {_MIN_BODY_LEN}-{_MAX_BODY_LEN} digits, got {len(body)}: {rut!r}",
        )
    # Strict ASCII gate. ``str.isdigit()`` would accept full-width
    # and many other Unicode digit scripts; an NFKC pre-pass already
    # folded the common case (U+FF10-FF19 -> 0-9), but a body that
    # still contains a non-ASCII digit at this point is a canonical-
    # form hazard — the downstream Postgres column stores ASCII, so
    # a mismatch here would silently never join.
    if not all(c in _ASCII_DIGITS for c in body):
        raise InvalidRut(f"rut body must be ASCII digits only: {rut!r}")

    if len(dv_raw) != 1:
        raise InvalidRut(f"rut check digit must be a single character: {rut!r}")
    dv_upper = dv_raw.upper()
    # DV must be ASCII 0-9 or ASCII K (the NFKC pass already folded
    # any full-width variants). A lingering non-ASCII character raises.
    if not (dv_upper in _ASCII_DIGITS or dv_upper == "K"):
        raise InvalidRut(f"rut check digit must be ASCII 0-9 or K: {rut!r}")

    expected = _compute_dv(body)
    if dv_upper != expected:
        raise InvalidRut(f"rut check digit mismatch: expected {expected}, got {dv_upper}")

    return body, dv_upper


def _compute_dv(body: str) -> str:
    """Standard Chilean modulo-11 check digit.

    Right-to-left traversal with weights cycling 2,3,4,5,6,7 (repeating
    from 2 after 7). `11 - (sum % 11)` -> "0" if 11, "K" if 10, else
    the digit itself.
    """
    total = 0
    for i, ch in enumerate(reversed(body)):
        weight = (i % 6) + 2  # 2,3,4,5,6,7,2,3,...
        total += int(ch) * weight
    rem = 11 - (total % 11)
    if rem == 11:
        return "0"
    if rem == 10:
        return "K"
    return str(rem)
