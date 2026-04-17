"""TokenBucket tests.

The bucket is the hottest correctness risk in the whole harness: DeQuienes
enforces 1 request/second globally, and the only thing standing between our
async pipeline and a 429 storm is this primitive. The rate-limit invariant pins it down
further — *every* DeQuienes call must go through the process-singleton
bucket; no code path may instantiate a second one or bypass `acquire()`.

These tests pin down the five properties that matter:

1. Sequential `acquire()` calls respect the configured gap.
2. N concurrent callers on a 1 r/s bucket never burst (no two consecutive
   acquires within <0.99s).
3. A saturated bucket raises `TokenBucketSaturated` rather than silently
   blocking forever.
4. Each `TokenBucket` instance owns its own lock / next-slot state (so
   tests and Toolbox singleton wiring stay compositional).

Failure mode we're defending against: a naive `asyncio.sleep(gap)` inside
the lock would serialise, but a naive "release lock then sleep" without
an explicit `next_slot` reservation would let N concurrent callers all
read `now()` at the same instant and fan out without waiting.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from audit_agents.primitives import TokenBucket, TokenBucketSaturated

pytestmark = pytest.mark.asyncio


async def test_acquire_allows_one_per_second() -> None:
    """Three sequential acquires on a 1 r/s bucket take >= 2s total.

    Gap math: first acquire is free (t=0), second must wait 1s, third
    must wait another 1s — so 2s of cumulative sleep minimum.
    """
    bucket = TokenBucket(rate_per_sec=1.0)

    t0 = time.monotonic()
    await bucket.acquire()
    await bucket.acquire()
    await bucket.acquire()
    elapsed = time.monotonic() - t0

    # Leave a little slack against scheduler jitter — the guarantee is
    # "no faster than 1 r/s", not "exactly 2.0s".
    assert elapsed >= 2.0 - 0.05, f"expected >= ~2s, got {elapsed:.3f}s"


async def test_concurrent_acquires_preserve_gap() -> None:
    """10 concurrent acquires on a 1 r/s bucket respect the gap.

    This is the invariant the rest of the codebase depends on. If this
    test ever goes green on a buggy implementation (e.g. one that releases
    the lock before reserving the next slot) it is the only thing standing
    between us and a 429 storm at production scale.
    """
    bucket = TokenBucket(rate_per_sec=1.0)
    n = 10

    async def one_acquire() -> float:
        await bucket.acquire()
        return time.monotonic()

    timestamps = await asyncio.gather(*(one_acquire() for _ in range(n)))
    timestamps.sort()

    gaps = [timestamps[i + 1] - timestamps[i] for i in range(len(timestamps) - 1)]
    min_gap = min(gaps)

    # Print timing evidence for diagnosing rate-limit regressions.
    print(f"\n[test_concurrent_acquires_preserve_gap] min_gap = {min_gap:.4f}s")

    # 0.99s allows minor scheduler noise around the 1 r/s contract. A correctly-implemented
    # bucket will hit ~1.000s within scheduler jitter; a broken bucket
    # (missing lock, missing next-slot reservation) will spike below 0.01s.
    assert min_gap >= 0.99, f"gap {min_gap:.4f}s violates 1 r/s invariant"


async def test_max_wait_saturates_raises() -> None:
    """A second acquire with max_wait_sec=0.1 on a 1 r/s bucket saturates.

    First acquire consumes the t=0 slot; second would have to wait ~1s,
    which exceeds 0.1s, so we must raise `TokenBucketSaturated` rather
    than silently queue for a full second.
    """
    bucket = TokenBucket(rate_per_sec=1.0)

    # First acquire is free.
    await bucket.acquire()

    # Second must wait ~1s, which exceeds the 0.1s budget.
    with pytest.raises(TokenBucketSaturated):
        await bucket.acquire(max_wait_sec=0.1)


async def test_max_wait_zero_rejects_immediately() -> None:
    """`max_wait_sec=0.0` should reject any wait > 0 immediately.

    This is the idiom the Toolbox layer will use to implement "try to
    acquire but don't block" — useful for opportunistic reads.
    """
    bucket = TokenBucket(rate_per_sec=1.0)

    await bucket.acquire()  # consumes t=0
    with pytest.raises(TokenBucketSaturated):
        await bucket.acquire(max_wait_sec=0.0)


async def test_instances_do_not_share_state() -> None:
    """Two separate TokenBucket() instances must own independent state.

    This test proves the class is not implicitly singleton via a class
    variable — the Phase-4 Toolbox holds the canonical process-wide
    instance, but tests and tooling must be free to construct isolated
    buckets for unit testing without cross-contamination.
    """
    bucket_a = TokenBucket(rate_per_sec=1.0)
    bucket_b = TokenBucket(rate_per_sec=1.0)

    # Saturate bucket_a.
    await bucket_a.acquire()

    # bucket_b must still be free — its first acquire is t=0 relative to
    # its own clock, with no influence from bucket_a.
    t0 = time.monotonic()
    await bucket_b.acquire(max_wait_sec=0.05)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.05, f"bucket_b should have been free, waited {elapsed:.4f}s"
