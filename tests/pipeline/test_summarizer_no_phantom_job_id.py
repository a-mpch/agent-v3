"""Fix 1 — summarizer prompt must NOT contain the literal job=42 example.

The prompt template historically ships with example evidence locators
like `pipeline_state[job=42, stage=orders].flagged[3]`. The LLM was
copying `job=42` verbatim into every emitted EvidenceRef.locator,
breaking the auditor CLI's locator resolver (it ends up looking up a
non-existent pipeline_state row with job_id=42).

Fix: bind the actual job_id into the prompt examples at agent-construction
time (the summarizer factory accepts a `job_id` kwarg; when given, it
substitutes `{{job_id}}` in the prompt template; when absent, it leaves
the template token intact so AST scans keep passing).
"""

from __future__ import annotations

from audit_agents.agents import summarizer


def test_default_summarizer_prompt_has_no_hardcoded_job_42() -> None:
    """The raw prompt file must not contain the literal `job=42`."""
    agent = summarizer(None)  # type: ignore[arg-type]
    assert "job=42" not in agent.instructions, (
        "Prompt template leaks a hardcoded `job=42` example — the LLM "
        "copies this verbatim into every EvidenceRef.locator, breaking "
        "the auditor-CLI locator resolver."
    )


def test_summarizer_prompt_with_job_id_injects_into_examples() -> None:
    """When the factory is called with `job_id=99`, examples reference job=99."""
    agent = summarizer(None, job_id=99)  # type: ignore[arg-type, call-arg]
    assert "job=99" in agent.instructions, (
        "Prompt must render the actual job_id into EvidenceRef example "
        "locators so the LLM has a concrete value to emit."
    )
    # And the old magic number must not survive the render.
    assert "job=42" not in agent.instructions


def test_summarizer_prompt_with_job_id_1000_injects() -> None:
    """Different job_id renders as expected — no residual template token."""
    agent = summarizer(None, job_id=1000)  # type: ignore[arg-type, call-arg]
    assert "job=1000" in agent.instructions
    assert "{{job_id}}" not in agent.instructions
    assert "job=42" not in agent.instructions


def test_summarizer_prompt_file_uses_template_token() -> None:
    """The on-disk template uses `{{job_id}}` so `job=42` never appears."""
    from pathlib import Path

    from audit_agents import agents as agents_mod

    prompts_dir = Path(agents_mod.__file__).resolve().parent / "prompts"
    template = (prompts_dir / "summarizer.v1.txt").read_text(encoding="utf-8")
    assert "job=42" not in template, (
        "Prompt file still contains the literal job=42 example — Fix 1 "
        "requires this to be a template token."
    )
    assert "{{job_id}}" in template, "Prompt file must use {{job_id}} token."
