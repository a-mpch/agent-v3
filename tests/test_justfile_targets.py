"""Justfile exposes the required targets.

We do not shell out to `just`; we grep the Justfile text for target declarations
(a line starting with the target name followed by optional args and a colon).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
JUSTFILE = REPO_ROOT / "Justfile"

REQUIRED_TARGETS = ("up", "down", "verify", "shell-pg")


def _justfile_text() -> str:
    assert JUSTFILE.is_file(), "Justfile must exist at repo root"
    return JUSTFILE.read_text(encoding="utf-8")


def test_justfile_declares_required_targets() -> None:
    text = _justfile_text()
    missing: list[str] = []
    for target in REQUIRED_TARGETS:
        # Target declarations start at line start, followed by optional arg list,
        # optional dependency list, then a colon. Recipe prefix chars (@-) may precede
        # in recipe bodies but not in target declarations, so ^ is sufficient.
        pattern = rf"(?m)^{re.escape(target)}\b[^\n]*:"
        if not re.search(pattern, text):
            missing.append(target)
    assert not missing, f"Justfile missing target declarations: {missing}"
