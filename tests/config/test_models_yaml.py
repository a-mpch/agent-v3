"""`config/models.yaml` + `model_for(role)` contract.

Seven roles, single canonical model id, explicit pricing overrides per
the pricing notes (LiteLLM has no entry for `xai/grok-4.20-reasoning` so
we register one).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from audit_agents.config import VALID_ROLES, model_for

CANONICAL_MODEL_ID = "litellm/xai/grok-4.20-reasoning"


def test_seven_roles_resolve() -> None:
    """Each of the seven MVP roles resolves to the canonical Grok model id."""
    expected_roles = {
        "order_analyzer",
        "ubo_researcher",
        "dipres_xref",
        "council_contrarian",
        "council_multiperspective",
        "council_strategic",
        "summarizer",
    }
    assert frozenset(expected_roles) == VALID_ROLES
    for role in expected_roles:
        cfg = model_for(role)
        assert cfg.role == role
        assert cfg.litellm_model_id == CANONICAL_MODEL_ID


def test_unknown_role_raises() -> None:
    """`model_for` rejects unknown roles with a helpful KeyError."""
    with pytest.raises(KeyError):
        model_for("bogus")


def test_pricing_overrides_applied() -> None:
    """Observed pricing values must land on every role's pricing block."""
    cfg = model_for("council_contrarian")
    assert cfg.pricing is not None
    assert cfg.pricing.input_per_mtok == Decimal("2.00")
    assert cfg.pricing.output_per_mtok == Decimal("6.00")
    assert cfg.pricing.cache_read_per_mtok == Decimal("0.20")


def test_prompt_version_default() -> None:
    """Every role carries a non-empty prompt_version (defaults to 'v1')."""
    for role in VALID_ROLES:
        cfg = model_for(role)
        assert isinstance(cfg.prompt_version, str)
        assert cfg.prompt_version != ""
