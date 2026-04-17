"""Smoke test — development environment scaffolding exists.

Every required scaffold file must exist at repo root, and the one-off
LiteLLM spike script must stay deleted.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_FILES = (
    "pyproject.toml",
    ".python-version",
    "docker-compose.yml",
    ".env.example",
    "Justfile",
    ".pre-commit-config.yaml",
)


def test_required_files_exist() -> None:
    missing = [name for name in REQUIRED_FILES if not (REPO_ROOT / name).is_file()]
    assert not missing, f"missing required scaffold files: {missing}"


def test_spike_script_is_deleted() -> None:
    """The LiteLLM spike is ephemeral — it must NOT remain in the tree.

    The spike file itself MUST stay absent.
    """
    spike = REPO_ROOT / "scripts" / "spike_litellm_grok.py"
    assert not spike.exists(), "scripts/spike_litellm_grok.py must stay deleted"
