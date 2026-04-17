"""Evidence lineage + `EvidenceRef.locator` resolver.

Grammar:

    pipeline_state[job=<job_id>, stage=<stage_name>].<dotted.path>[<idx>]

A locator always starts with `pipeline_state[job=<int>, stage=<name>]`
and may optionally continue with a dotted field path, with numeric
subscripts `[<int>]` indexing into JSON arrays. Examples:

- `pipeline_state[job=42, stage=orders].flagged[3]`
  → 4th flagged order in the order-analyzer output for job 42.
- `pipeline_state[job=42, stage=council].opinions[5].reasoning`
  → the 6th council opinion's reasoning prose
  (round 2, `strategic` / Ava Sterling).

`parse_locator(s)` returns typed `LocatorParts(job_id, stage_name, path)`;
`resolve(locator, conn)` queries pipeline_state and navigates the JSONB
sub-document.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Protocol


class LocatorParseError(ValueError):
    """Raised by `parse_locator` when the input does not match the grammar."""


@dataclass(frozen=True)
class LocatorParts:
    """Parsed locator tokens.

    `path` is a flat list of segment tokens — `str` for dict keys, `int`
    for array indices — in the order they should be applied to the
    JSONB sub-document.
    """

    job_id: int
    stage_name: str
    path: list[str | int]


# Match `pipeline_state[job=<int>, stage=<name>]` followed by an optional
# `.<dotted.path>` where each segment can be a bareword and each segment
# may be followed by one or more `[<int>]` subscripts.
_HEAD_RE = re.compile(
    r"^pipeline_state\[\s*job\s*=\s*(?P<job>-?\d+)\s*,"
    r"\s*stage\s*=\s*(?P<stage>[A-Za-z_][A-Za-z0-9_]*)\s*\](?P<tail>.*)$"
)
_SEGMENT_RE = re.compile(r"(?P<key>[A-Za-z_][A-Za-z0-9_]*)|\[(?P<idx>-?\d+)\]")


def parse_locator(locator: str) -> LocatorParts:
    """Parse a locator string into typed parts."""
    head = _HEAD_RE.match(locator.strip())
    if not head:
        raise LocatorParseError(f"malformed locator: {locator!r}")
    try:
        job_id = int(head.group("job"))
    except ValueError as exc:  # pragma: no cover - regex already guards digits
        raise LocatorParseError(f"non-integer job in {locator!r}") from exc
    stage = head.group("stage")
    tail = head.group("tail") or ""
    if tail.startswith("."):
        tail = tail[1:]

    path: list[str | int] = []
    pos = 0
    while pos < len(tail):
        # Skip leading separators.
        if tail[pos] == ".":
            pos += 1
            continue
        m = _SEGMENT_RE.match(tail, pos)
        if not m:
            raise LocatorParseError(f"unparseable tail {tail[pos:]!r} in {locator!r}")
        if m.group("key") is not None:
            path.append(m.group("key"))
        else:
            path.append(int(m.group("idx")))
        pos = m.end()
    return LocatorParts(job_id=job_id, stage_name=stage, path=path)


def navigate(doc: Any, path: list[str | int]) -> Any:
    """Descend `doc` by each segment of `path`; return the final value."""
    cur: Any = doc
    for seg in path:
        cur = cur[seg]
    return cur


class _Conn(Protocol):
    async def fetchrow(self, sql: str, *args: Any) -> Any: ...  # pragma: no cover


async def resolve(locator: str, conn: _Conn) -> Any:
    """Parse `locator`, fetch the pipeline_state row, navigate the JSONB doc."""
    parts = parse_locator(locator)
    row = await conn.fetchrow(
        "SELECT output_json FROM pipeline_state WHERE job_id = $1 AND stage_name = $2",
        parts.job_id,
        parts.stage_name,
    )
    if row is None:
        raise LookupError(
            f"no pipeline_state row for job={parts.job_id} stage={parts.stage_name!r}"
        )
    raw = row["output_json"]
    # asyncpg decodes JSONB as str by default; psycopg3 gives us a dict directly.
    doc = json.loads(raw) if isinstance(raw, str | bytes) else raw
    return navigate(doc, parts.path)


__all__ = [
    "LocatorParseError",
    "LocatorParts",
    "navigate",
    "parse_locator",
    "resolve",
]
