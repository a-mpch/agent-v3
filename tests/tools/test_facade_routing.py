"""Every tool MUST route upstream I/O through ``ctx.context.facade.*``.

Pre-fix, the ``@function_tool`` wrappers in
``src/audit_agents/tools/{chilecompra,ministries,dipres,supplier_rut}.py``
called ``ctx.context.chilecompra.<method>`` /
``ctx.context.ministries.<method>`` / ``ctx.context.dipres.<method>``
directly. That bypasses the mode-aware :class:`ConnectorFacade`, so every
tool invocation in real mode hit the fixture-mode SQL (e.g.
``WHERE supplier_rut = $1`` on a real ``purchase_orders`` table whose
only supplier column is ``supplier_code``). The first real-mode drain
crashed every tool with ``UndefinedColumnError``.

Post-fix, each tool awaits ``ctx.context.facade.<method>`` — the facade
dispatches on ``settings.audit_agents_mode`` and calls either the
fixture or the ``*_real`` variant.

This is an AST-level structural test: it parses each tool module and
asserts no ``ctx.context.chilecompra`` / ``.ministries`` / ``.dipres``
attribute access remains. The dq-bucket path (``ctx.context.dq_bucket``)
and the cache path (``ctx.context.cache``) stay untouched because
those are process-singletons owned by the Toolbox, not upstream
connectors.
"""

from __future__ import annotations

import ast
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent.parent.parent / "src" / "audit_agents" / "tools"

_FORBIDDEN_CTX_ATTRS = frozenset({"chilecompra", "ministries", "dipres"})


def _scan_forbidden_ctx_access(
    path: Path,
) -> list[tuple[int, str]]:
    """Return ``(lineno, attr)`` pairs for every ``ctx.context.<attr>``
    where ``attr`` is one of the forbidden upstream connector names.

    The node shape we reject looks like ``ctx.context.chilecompra`` —
    an ``Attribute`` whose ``value`` is itself an ``Attribute`` named
    ``context`` whose ``value`` is an ``ast.Name`` whose ``id`` is
    ``ctx``. Any deeper chain (``ctx.context.chilecompra.foo``) is
    caught by this same top-level match because the outer
    ``Attribute`` node we inspect is the inner one.
    """
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(path))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if node.attr not in _FORBIDDEN_CTX_ATTRS:
            continue
        inner = node.value
        if not isinstance(inner, ast.Attribute) or inner.attr != "context":
            continue
        outer = inner.value
        if not isinstance(outer, ast.Name) or outer.id != "ctx":
            continue
        hits.append((node.lineno, node.attr))
    return hits


def test_no_tool_references_ctx_context_chilecompra_dipres_or_ministries() -> None:
    """Every ``@function_tool`` must go through ``ctx.context.facade.*``.

    Scans every ``.py`` file under ``src/audit_agents/tools/`` (recursively
    — the directory is flat today but the recursion guards against a future
    sub-package). Fails loudly with file + line citations if any module
    still shells out to a raw connector.
    """
    offenders: list[str] = []
    for py in sorted(_TOOLS.rglob("*.py")):
        if py.name in {"__init__.py", "_failure.py"}:
            continue
        for lineno, attr in _scan_forbidden_ctx_access(py):
            rel = py.relative_to(_TOOLS.parent.parent.parent)
            offenders.append(f"{rel}:{lineno}: ctx.context.{attr}")
    assert not offenders, (
        "Tools must route upstream I/O through ctx.context.facade.*; "
        "direct connector access bypasses the mode-aware facade and breaks "
        "real-mode runs. Offenders:\n  " + "\n  ".join(offenders)
    )
