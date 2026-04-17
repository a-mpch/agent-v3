"""Every DeQuienes tool awaits the singleton bucket.

Two probes:

1. **AST probe** — parse `tools/dequienes.py` and `tools/supplier_rut.py`; for
   every `async def` (the function_tool decorator wraps async functions), walk
   the body and assert at least one `await ctx.context.dq_bucket.acquire(...)`
   call node is present. No DQ tool may bypass the singleton.

2. **Ripgrep probe** — `TokenBucket(` may only be constructed once across the
   whole `src/audit_agents/` tree, inside `toolbox.py::build_toolbox`. Any
   second construction is an I5 violation.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent.parent / "src" / "audit_agents"

# Files that are required to contain bucket acquires on every async tool.
_DQ_TOOL_FILES = [
    _SRC / "tools" / "dequienes.py",
    _SRC / "tools" / "supplier_rut.py",
]


def _is_bucket_acquire(node: ast.AST) -> bool:
    """Match `await ctx.context.dq_bucket.acquire(...)` (args ignored)."""
    if not isinstance(node, ast.Await):
        return False
    call = node.value
    if not isinstance(call, ast.Call):
        return False
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr != "acquire":
        return False
    # func.value must be `ctx.context.dq_bucket`.
    dq = func.value
    if not isinstance(dq, ast.Attribute) or dq.attr != "dq_bucket":
        return False
    ctx_ctx = dq.value
    if not isinstance(ctx_ctx, ast.Attribute) or ctx_ctx.attr != "context":
        return False
    ctx = ctx_ctx.value
    return isinstance(ctx, ast.Name) and ctx.id == "ctx"


def _collect_async_tool_funcs(mod: ast.Module) -> list[ast.AsyncFunctionDef]:
    """Return every `@function_tool`-decorated `async def` at module top level."""
    out: list[ast.AsyncFunctionDef] = []
    for node in mod.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        # Must carry a `function_tool` decorator (call or bare).
        decorated = False
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and _decorator_name(dec.func) == "function_tool":
                decorated = True
                break
            if _decorator_name(dec) == "function_tool":
                decorated = True
                break
        if decorated:
            out.append(node)
    return out


def _decorator_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _function_contains_bucket_acquire(func: ast.AsyncFunctionDef) -> bool:
    return any(_is_bucket_acquire(n) for n in ast.walk(func))


def test_every_dequienes_tool_awaits_shared_bucket() -> None:
    violations: list[str] = []
    for path in _DQ_TOOL_FILES:
        assert path.is_file(), f"expected tool file {path} to exist"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        tools = _collect_async_tool_funcs(tree)
        assert tools, f"no @function_tool-decorated async funcs found in {path.name}"
        for t in tools:
            if not _function_contains_bucket_acquire(t):
                violations.append(f"{path.name}::{t.name}")
    assert not violations, (
        f"The following DeQuienes tools do not await ctx.context.dq_bucket.acquire(): {violations}"
    )


def test_token_bucket_is_constructed_exactly_once() -> None:
    """Only `toolbox.py::build_toolbox` may instantiate `TokenBucket`."""
    src = _SRC
    result = subprocess.run(
        ["rg", "--no-heading", "--line-number", r"TokenBucket\(", str(src)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode in (0, 1), f"rg failed: {result.stderr}"
    matches = [ln for ln in result.stdout.splitlines() if ln.strip()]
    # Every match must point at toolbox.py.
    offenders = [m for m in matches if "/toolbox.py" not in m]
    assert not offenders, "TokenBucket( constructed outside toolbox.py:\n" + "\n".join(offenders)
    toolbox_matches = [m for m in matches if "/toolbox.py" in m]
    assert len(toolbox_matches) == 1, (
        f"expected exactly one TokenBucket( in toolbox.py, got {len(toolbox_matches)}: "
        f"{toolbox_matches}"
    )


def test_no_module_level_toolbox_construction_in_tools() -> None:
    """Tools must pull Toolbox from `ctx.context`; no module-level singletons."""
    tools_dir = _SRC / "tools"
    for path in sorted(tools_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            # Reject any top-level assignment that constructs a Toolbox or
            # calls `build_toolbox` — those belong to the process entrypoint.
            if isinstance(node, ast.Assign) and _is_banned_construction(node.value):
                raise AssertionError(f"{path.name} creates a Toolbox/build_toolbox at module level")


def _is_banned_construction(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    target = node.func
    if isinstance(target, ast.Name) and target.id in {"Toolbox", "build_toolbox"}:
        return True
    return isinstance(target, ast.Attribute) and target.attr in {"Toolbox", "build_toolbox"}
