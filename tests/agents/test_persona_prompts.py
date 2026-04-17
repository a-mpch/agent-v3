"""Verbatim persona system prompts.

Johannes / Alex Rivera / Ava Sterling system prompts are fixed as
*verbatim* strings. The council's behaviour depends on persona differentiation
being 100 % prompt-driven (ADR-001 — single base model). If the prompts
drift, reproducibility breaks silently because the `prompt_version` field
in `audit_results.prompt_versions` would still read 'v1' even though the
rendered instructions differ.

Guarantees:

1. All three prompts are non-empty strings of ≥ 500 chars (personas are
   deliberately long — shorter means someone truncated them).
2. Each prompt contains its persona name at the exact casing SPEC uses
   ("Johannes", "Alex Rivera", "Ava Sterling").
3. Each prompt contains the `CouncilOpinion` schema reference — it's the
   contract the orchestrator appends a `round=N` hint against.
4. Prompts are byte-stable across imports: a second `importlib.reload`
   returns the same string object (no f-strings, no env lookups).
"""

from __future__ import annotations

import importlib


def _import_personas():  # type: ignore[no-untyped-def]
    return importlib.import_module("audit_agents.prompts.personas")


def test_all_three_prompts_defined() -> None:
    m = _import_personas()
    assert isinstance(m.COUNCIL_CONTRARIAN_SYSTEM_PROMPT, str)
    assert isinstance(m.COUNCIL_MULTIPERSPECTIVE_SYSTEM_PROMPT, str)
    assert isinstance(m.COUNCIL_STRATEGIC_SYSTEM_PROMPT, str)


def test_contrarian_prompt_contains_johannes() -> None:
    m = _import_personas()
    p = m.COUNCIL_CONTRARIAN_SYSTEM_PROMPT
    assert len(p) >= 500, f"contrarian prompt too short: {len(p)} chars"
    assert "Johannes" in p
    assert "Contrarian" in p
    assert "CouncilOpinion" in p


def test_multiperspective_prompt_contains_alex_rivera() -> None:
    m = _import_personas()
    p = m.COUNCIL_MULTIPERSPECTIVE_SYSTEM_PROMPT
    assert len(p) >= 500, f"multiperspective prompt too short: {len(p)} chars"
    assert "Alex Rivera" in p
    assert "Multi-Perspective" in p
    assert "CouncilOpinion" in p


def test_strategic_prompt_contains_ava_sterling() -> None:
    m = _import_personas()
    p = m.COUNCIL_STRATEGIC_SYSTEM_PROMPT
    assert len(p) >= 500, f"strategic prompt too short: {len(p)} chars"
    assert "Ava Sterling" in p
    assert "Strategic" in p
    assert "CouncilOpinion" in p


def test_prompts_are_byte_stable_across_reload() -> None:
    """No dynamic interpolation — reloading the module returns the same text."""
    m1 = _import_personas()
    p1 = m1.COUNCIL_CONTRARIAN_SYSTEM_PROMPT
    m2 = importlib.reload(m1)
    p2 = m2.COUNCIL_CONTRARIAN_SYSTEM_PROMPT
    assert p1 == p2


def test_prompts_are_distinct() -> None:
    """Copy-paste accident guard — the three prompts must not be identical."""
    m = _import_personas()
    prompts = {
        m.COUNCIL_CONTRARIAN_SYSTEM_PROMPT,
        m.COUNCIL_MULTIPERSPECTIVE_SYSTEM_PROMPT,
        m.COUNCIL_STRATEGIC_SYSTEM_PROMPT,
    }
    assert len(prompts) == 3
