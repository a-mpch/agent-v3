"""DiskCache tests.

Pins down the four properties the rest of the pipeline depends on:

1. Round-trip: bytes written are bytes read.
2. Restart survival: a new DiskCache object pointing at the same root
   can read what an earlier object wrote. Without this, the 4h disk-cache
   invariant on DeQuienes reads evaporates on every harness
   restart.
3. Filesystem mode `0o700` on the bucket directory (the
   only filesystem-level PII protection we run, because RUTs live in
   the cache bodies).
4. Canonical keying: `make_key` is stable across dict-key-order
   permutations so repeat calls always hit the same cache slot.

We also cover TTL expiry and the miss path because they are small
tests and the implementation is right there anyway.
"""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from audit_agents.primitives import DiskCache
from audit_agents.primitives.disk_cache import make_key


def test_write_then_read_returns_bytes(tmp_path: Path) -> None:
    cache = DiskCache(root=tmp_path)
    cache.set("dequienes", "abc123", b"hello world")
    assert cache.get("dequienes", "abc123") == b"hello world"


def test_get_returns_none_on_miss(tmp_path: Path) -> None:
    cache = DiskCache(root=tmp_path)
    # Bucket doesn't even exist yet — must not crash.
    assert cache.get("dequienes", "never_written") is None


def test_cache_dir_mode_is_0o700(tmp_path: Path) -> None:
    """After first use, the bucket directory must have mode 0o700.

    Matches the owner-only filesystem cache mode requirement.
    We verify the mode bits directly with `stat` rather than trusting
    Python's `os.makedirs(mode=...)` to defeat the process umask.
    """
    cache = DiskCache(root=tmp_path)
    cache.set("dequienes", "abc", b"payload")

    bucket_path = tmp_path / "dequienes"
    st = os.stat(bucket_path)
    mode = stat.S_IMODE(st.st_mode)
    assert mode == 0o700, f"expected 0o700, got 0o{mode:o}"

    # Root should also be 0o700 — it's the parent of all buckets.
    root_st = os.stat(tmp_path)
    root_mode = stat.S_IMODE(root_st.st_mode)
    assert root_mode == 0o700, f"expected root 0o700, got 0o{root_mode:o}"


def test_restart_survives(tmp_path: Path) -> None:
    """Write with one DiskCache; read with a freshly-constructed one.

    This is the whole point of a disk cache — surviving process restarts.
    """
    cache_1 = DiskCache(root=tmp_path)
    cache_1.set("dequienes", "persist_me", b"written by cache_1")

    # Fully drop the first object; construct a new one at the same root.
    del cache_1
    cache_2 = DiskCache(root=tmp_path)
    assert cache_2.get("dequienes", "persist_me") == b"written by cache_1"


def test_sha256_keying_is_stable_across_dict_order() -> None:
    """Two equivalent bodies with different Python-side key order hash the same.

    JSON canonicalisation (sort_keys=True, compact separators) is what
    guarantees the replay lookup against the same logical request hits
    the same slot regardless of how the dict was constructed.
    """
    body_a = {"rut": "12345678-9", "distance": 2, "direction": "BOTH"}
    body_b = {"direction": "BOTH", "distance": 2, "rut": "12345678-9"}

    key_a = make_key("GET", "/graph/relationships", body_a)
    key_b = make_key("GET", "/graph/relationships", body_b)
    assert key_a == key_b

    # And the key must be a hex sha256 (64 chars) — no raw body leakage.
    assert len(key_a) == 64
    assert all(c in "0123456789abcdef" for c in key_a)


def test_make_key_differs_on_method_or_url() -> None:
    body = {"rut": "12345678-9"}
    assert make_key("GET", "/a", body) != make_key("POST", "/a", body)
    assert make_key("GET", "/a", body) != make_key("GET", "/b", body)
    assert make_key("GET", "/a", body) != make_key("GET", "/a", {"rut": "99999999-9"})


def test_ttl_expiry(tmp_path: Path) -> None:
    """A ttl_sec=0.1 entry must be gone after sleeping 0.2s."""
    cache = DiskCache(root=tmp_path)
    cache.set("dequienes", "short_lived", b"vanishing", ttl_sec=0.1)
    # Immediate read should succeed.
    assert cache.get("dequienes", "short_lived") == b"vanishing"
    time.sleep(0.2)
    assert cache.get("dequienes", "short_lived") is None


def test_key_uses_two_char_shard_prefix(tmp_path: Path) -> None:
    """File layout under a bucket: <first2>/<rest_of_key>.

    Guards against directory explosion when the DeQuienes cache fills up
    with tens of thousands of entries — ls'ing a flat directory with
    50k files is unpleasant, and some filesystems have hard caps per dir.
    """
    cache = DiskCache(root=tmp_path)
    # Use a deterministic key so we know where to look.
    key = "deadbeefcafebabe" + "0" * 48  # 64 hex chars — sha256 shape
    cache.set("dequienes", key, b"x")

    shard_dir = tmp_path / "dequienes" / key[:2]
    assert shard_dir.is_dir(), f"shard dir {shard_dir} missing"
    rest_path = shard_dir / key[2:]
    assert rest_path.is_file(), f"rest file {rest_path} missing"
