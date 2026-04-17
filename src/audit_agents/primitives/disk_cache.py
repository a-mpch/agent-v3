"""DiskCache primitive.

A simple, durable byte cache under `~/.cache/audit-agents/<bucket>/`.
Used by the DeQuienes connector to short-circuit repeat calls within
the 4-hour TTL window and to survive harness restarts without re-burning the
1 r/s budget.

Design:

- **Root directory** is `~/.cache/audit-agents/` by default, created
  with mode `0o700` (owner-only for raw-RUT payloads in cache bodies).
  We explicitly `os.chmod` the
  directory after `mkdir` to defeat any umask contribution the process
  may have inherited.
- **Bucket layout** is `<root>/<bucket>/<first2>/<rest_of_key>` — the
  two-char shard prefix caps per-directory file counts at 256 siblings,
  which keeps `ls` and `readdir` performant even with tens of thousands
  of cached entries.
- **Keying** is `sha256(method || url || canonical_body_json)` where the
  body JSON is serialised with `sort_keys=True, separators=(",", ":")`.
  This produces a stable hex key regardless of Python-side dict order
  or whitespace. See `make_key`.
- **File format** is a 2-line ASCII header followed by raw bytes. Line
  1 is the UNIX-timestamp expiry (or the literal string `never`); line
  2 is the payload length in bytes; the rest of the file is the value.
  Keeping the header human-readable makes on-disk debugging easy (grep
  through the cache dir to find a suspicious entry) at the cost of a
  few extra bytes per entry.

**Thread/async safety:** the cache is single-process; concurrent
writers to the *same key* race on `rename`. We accept the last-writer-
wins semantics because the DeQuienes layer above us already serialises
through the global TokenBucket, so two concurrent callers targeting the
same key are rare and their payloads are identical anyway.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

_DEFAULT_ROOT = Path.home() / ".cache" / "audit-agents"


def make_key(method: str, url: str, body: Any) -> str:
    """Stable cache key for an HTTP-shaped request.

    Canonicalises the body via `json.dumps(..., sort_keys=True,
    separators=(",", ":"))` so two dicts with different key-order
    produce the same key. Returns a 64-char lowercase hex sha256 hash.

    Examples:
      >>> make_key("GET", "/entity/1-9", None)
      '...'
      >>> make_key("POST", "/x", {"b": 1, "a": 2}) == make_key("POST", "/x", {"a": 2, "b": 1})
      True
    """
    body_canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    raw = f"{method}\n{url}\n{body_canonical}".encode()
    return hashlib.sha256(raw).hexdigest()


class DiskCache:
    """Process-wide byte cache backed by `~/.cache/audit-agents/<bucket>/`.

    Singleton-ish: tests and ad-hoc tools may construct their own, but the
    production instance is held by the `Toolbox` and injected into
    the DeQuienes connector. Multiple instances pointing at the same root
    are safe to coexist — the on-disk format is the only shared state.
    """

    def __init__(self, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else _DEFAULT_ROOT
        self._ensure_dir(self._root)

    # ---------------------------------------------------------------------
    # Public API.
    # ---------------------------------------------------------------------

    def get(self, bucket: str, key: str) -> bytes | None:
        """Return cached bytes, or `None` on miss / expired / malformed entry."""
        path = self._path(bucket, key)
        if not path.is_file():
            return None
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        # Parse header: two ASCII lines terminated by '\n' then payload bytes.
        # A malformed header is treated as a miss (robustness — a partially-
        # written file from a crashed process should not propagate as a
        # cache hit).
        try:
            first_nl = raw.index(b"\n")
            second_nl = raw.index(b"\n", first_nl + 1)
        except ValueError:
            return None
        expiry_line = raw[:first_nl].decode("ascii", errors="replace").strip()
        length_line = raw[first_nl + 1 : second_nl].decode("ascii", errors="replace").strip()
        payload = raw[second_nl + 1 :]
        try:
            expected_len = int(length_line)
        except ValueError:
            return None
        if len(payload) != expected_len:
            return None
        if expiry_line != "never":
            try:
                expiry = float(expiry_line)
            except ValueError:
                return None
            if time.time() >= expiry:
                # Lazy eviction on read — we could unlink, but leaving the
                # file in place keeps `get` a pure read and defers disk I/O
                # to a dedicated sweeper if we ever add one.
                return None
        return payload

    def set(
        self,
        bucket: str,
        key: str,
        value: bytes,
        *,
        ttl_sec: float | None = None,
    ) -> None:
        """Write `value` under `(bucket, key)`; evict lazily on read after `ttl_sec`.

        The write is atomic-per-file: we write to a temp file in the same
        directory (so `rename` stays on one filesystem) and `os.replace`
        it into place. Readers never observe a partial file.
        """
        bucket_dir = self._root / bucket
        self._ensure_dir(bucket_dir)
        shard_dir = bucket_dir / key[:2]
        self._ensure_dir(shard_dir)

        expiry_line = "never" if ttl_sec is None else f"{time.time() + ttl_sec:.6f}"
        header = f"{expiry_line}\n{len(value)}\n".encode("ascii")

        target = shard_dir / key[2:]
        # NamedTemporaryFile in the same directory guarantees `os.replace`
        # stays on one filesystem (so it's atomic). `delete=False` because
        # we rename it; the except clause unlinks on failure.
        #
        # We do not use NamedTemporaryFile as a context manager because
        # the sequence is write -> flush -> fsync -> close -> replace, and
        # a context manager would try to close+delete on exit, fighting
        # the replace step. Manual lifecycle management is the correct
        # idiom for atomic-rename temp files.
        tmp = tempfile.NamedTemporaryFile(  # noqa: SIM115
            dir=str(shard_dir), delete=False, prefix=".tmp-", suffix=".cache"
        )
        try:
            tmp.write(header)
            tmp.write(value)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(tmp.name, target)
        except BaseException:
            # Best-effort cleanup, then re-raise the original error.
            with contextlib.suppress(OSError):
                os.unlink(tmp.name)
            raise

    # ---------------------------------------------------------------------
    # Internals.
    # ---------------------------------------------------------------------

    def _path(self, bucket: str, key: str) -> Path:
        # Keys must be >= 2 chars to shard. `make_key` returns 64-char
        # sha256 hashes so this is always satisfied for our internal
        # callers; for defensive programming we fall back to a flat
        # layout for very short keys (tests may use them).
        if len(key) < 2:
            return self._root / bucket / key
        return self._root / bucket / key[:2] / key[2:]

    @staticmethod
    def _ensure_dir(path: Path) -> None:
        """Create `path` with mode 0o700; chmod to defeat umask.

        `os.makedirs(mode=...)` is advisory only — the process umask
        (commonly 022 on macOS and Linux) is ANDed in. An explicit
        `os.chmod` after creation is the only reliable way to land on
        exactly 0o700. No-op if the directory already exists with the
        correct mode.
        """
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Even on first creation, umask strips the group/other bits so
        # our requested mode is honoured more by luck than design.
        # Explicit chmod is required because umask can strip mode bits.
        current = stat.S_IMODE(os.stat(path).st_mode)
        if current != 0o700:
            os.chmod(path, 0o700)
