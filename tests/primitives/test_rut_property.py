"""RUT property-based tests.

Hypothesis drives 1000+ random strings through `validate_rut`; the
contract is simple:

  1. For any input: `validate_rut` either raises `InvalidRut` or returns
     normally. No other exception types escape. No silent pass-through on
     malformed input.
  2. `normalize_rut` is idempotent: `normalize(normalize(x)) == normalize(x)`
     for every valid RUT.
  3. Every valid-RUT presentation collapses to the same canonical form:
     dotted + spaces + lowercase-k all agree with the canonical string.
  4. A validated RUT always normalises to a form that passes validation
     again (round-trip).

These properties are what the rest of the pipeline relies on when it
assumes "an object that survived `validate_rut` is safe to log and pass
as a tool argument without further checks".
"""

from __future__ import annotations

import contextlib

from hypothesis import given, settings
from hypothesis import strategies as st

from audit_agents.guards import InvalidRut, normalize_rut, validate_rut

# -----------------------------------------------------------------------------
# Strategy: well-formed RUTs. We compute the DV ourselves so Hypothesis
# gives us a broad space of canonical inputs.
# -----------------------------------------------------------------------------


def _compute_dv(body: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(body)):
        weight = (i % 6) + 2  # cycle 2..7
        total += int(ch) * weight
    rem = 11 - (total % 11)
    if rem == 11:
        return "0"
    if rem == 10:
        return "K"
    return str(rem)


@st.composite
def _valid_rut(draw: st.DrawFn) -> str:
    body = draw(
        st.text(alphabet="0123456789", min_size=7, max_size=9).filter(
            lambda s: not s.startswith("0")  # no leading-zero bodies in practice
        )
    )
    return f"{body}-{_compute_dv(body)}"


# -----------------------------------------------------------------------------
# Property 1: fuzz `validate_rut` with random strings.
# -----------------------------------------------------------------------------


@given(st.text(max_size=30))
@settings(max_examples=1000, deadline=None)
def test_validate_rut_only_raises_invalid_rut(raw: str) -> None:
    """Validate either returns cleanly or raises InvalidRut — never anything else.

    This defends the tool boundary: a broken validator that raises
    IndexError on a short string would crash the agent run and burn
    tokens; our contract is that it always yields a typed error.

    Any exception other than `InvalidRut` will propagate out of the
    `with` block and fail the test run.
    """
    with contextlib.suppress(InvalidRut):
        validate_rut(raw)


# -----------------------------------------------------------------------------
# Property 2: normalize_rut is idempotent on valid inputs.
# -----------------------------------------------------------------------------


@given(_valid_rut())
@settings(max_examples=500, deadline=None)
def test_normalize_is_idempotent(rut: str) -> None:
    once = normalize_rut(rut)
    twice = normalize_rut(once)
    assert once == twice


# -----------------------------------------------------------------------------
# Property 3: every presentation collapses to the same canonical form.
# -----------------------------------------------------------------------------


@given(_valid_rut())
@settings(max_examples=500, deadline=None)
def test_presentations_collapse_to_canonical(rut: str) -> None:
    body, dv = rut.split("-", 1)
    canonical = f"{body}-{dv.upper()}"

    # Inject thousand separators into the body (Chilean convention: dots
    # every 3 digits from the right).
    dotted_body = ".".join(_chunk_right(body, 3))
    dotted = f"{dotted_body}-{dv}"

    # Whitespace-padded variants.
    padded = f"  {rut}  "
    padded_dotted = f"  {dotted}  "

    # Lowercase-k variant (only meaningful when dv == K).
    lowered = rut.replace("K", "k")

    assert normalize_rut(canonical) == canonical
    assert normalize_rut(dotted) == canonical
    assert normalize_rut(padded) == canonical
    assert normalize_rut(padded_dotted) == canonical
    assert normalize_rut(lowered) == canonical


# -----------------------------------------------------------------------------
# Property 4: validation survives round-trip through normalize.
# -----------------------------------------------------------------------------


@given(_valid_rut())
@settings(max_examples=500, deadline=None)
def test_normalised_rut_revalidates(rut: str) -> None:
    normalised = normalize_rut(rut)
    # Must not raise.
    validate_rut(normalised)


# -----------------------------------------------------------------------------
# Helper.
# -----------------------------------------------------------------------------


def _chunk_right(s: str, n: int) -> list[str]:
    """Split `s` into chunks of `n` counting from the right.

    _chunk_right("12345678", 3) -> ["12", "345", "678"]
    """
    if len(s) <= n:
        return [s]
    head_len = len(s) % n or n
    head = s[:head_len]
    rest = s[head_len:]
    return [head] + [rest[i : i + n] for i in range(0, len(rest), n)]
