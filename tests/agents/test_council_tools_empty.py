"""Council personas carry zero tools.

The council operates as a pure-reasoning layer over the analyzer stage
outputs. Granting a council agent any tool would let it fetch fresh
evidence mid-deliberation, breaking:

- Round 1 receives the canonical payload *built by the
  orchestrator*. A tool call would add an off-script input that the
  round-2 prompt could not faithfully replay.
- Round 2 replays the *exact* round-1 bundle to preserve Grok's
  prompt-cache discount. A tool call introduces non-cacheable content.
- Reproducibility — deterministic output at temperature=0 requires
  a deterministic input; tool calls introduce DB reads that may differ
  run-to-run.

Any future PR that attaches a tool to a council persona MUST justify it
with an explicit design change first; this test is the tripwire.
"""

from __future__ import annotations

from typing import Any

import pytest


@pytest.fixture
def fake_toolbox() -> Any:
    from tests.tools._helpers import make_fake_toolbox

    return make_fake_toolbox()


@pytest.mark.parametrize(
    "factory_name",
    ["council_contrarian", "council_multiperspective", "council_strategic"],
)
def test_council_persona_has_zero_tools(factory_name: str, fake_toolbox: Any) -> None:
    from audit_agents import agents as agents_mod

    factory = getattr(agents_mod, factory_name)
    agent = factory(fake_toolbox)
    assert agent.tools == [], (
        f"{factory_name} must carry zero tools — reasoning-only rule; "
        f"got {[t.name for t in agent.tools]}"
    )
