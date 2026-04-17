"""No inline model strings in `agents.py`.

Every agent factory resolves its model via `_llm("<role>")`, which in turn
reads `config/models.yaml`. The only place the `litellm/xai/grok-...` string
is allowed to appear is that YAML file. This test AST-parses `agents.py`
and walks every string constant; any match against `litellm/` or `xai/grok`
fails the build.

Catches: a well-intentioned developer hardcoding a model id to "just ship
this fix" — which silently bypasses the reproducibility snapshot that
writes `audit_results.model_versions` JSONB at run time.
"""

from __future__ import annotations

import ast
from pathlib import Path

AGENTS_PY = Path(__file__).resolve().parents[2] / "src" / "audit_agents" / "agents.py"

FORBIDDEN_SUBSTRINGS = ("litellm/", "xai/grok")


def test_agents_py_has_no_inline_model_strings() -> None:
    source = AGENTS_PY.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(AGENTS_PY))

    offenders: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for forbidden in FORBIDDEN_SUBSTRINGS:
                if forbidden in node.value:
                    offenders.append((node.lineno, node.value))
                    break

    assert not offenders, (
        "agents.py contains inline model-id strings. "
        "Resolve models via `_llm(role)` → `model_for(role)` instead.\n"
        + "\n".join(f"  line {lineno}: {value!r}" for lineno, value in offenders)
    )


def test_agents_py_defines_llm_helper() -> None:
    """`_llm(role)` is the mandatory indirection."""
    source = AGENTS_PY.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(AGENTS_PY))

    helper_defs = [
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_llm"
    ]
    assert helper_defs, "`_llm(role)` helper is required in agents.py"
    helper = helper_defs[0]
    # Exactly one positional `role` arg — keeping the shape stable also makes
    # `rg '_llm\("'` a reliable audit probe.
    arg_names = [a.arg for a in helper.args.args]
    assert arg_names == ["role"], arg_names
