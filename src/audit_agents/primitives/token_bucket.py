"""TokenBucket primitive.

Atomic time-slot reservation token bucket. The algorithm is not a naive
leaky bucket and not a "sleep then check" loop — both of those lose
correctness under concurrency. Instead:

  1. Acquire an `asyncio.Lock`.
  2. Read the monotonic clock.
  3. Compare against `self._next_slot` (the earliest moment at which the
     next caller is allowed to proceed).
  4. Compute `wait = max(0, self._next_slot - now)`.
  5. If `wait > max_wait_sec`, raise `TokenBucketSaturated` without
     mutating `_next_slot`.
  6. Otherwise advance `self._next_slot = max(now, self._next_slot) + gap`
     and release the lock.
  7. Sleep for `wait` outside the lock.

The lock is released *before* the sleep so N concurrent callers can
queue up reservations in O(N) operations rather than serialising end-
to-end. The key property is: step 6 runs under the lock, so every caller
atomically claims a *unique* time slot.

**Singleton: one instance per process; wired via Toolbox.**

Every DeQuienes call must go through the process-singleton bucket; no code path
may instantiate a second bucket or bypass `await bucket.acquire()`. Tests
instantiate the class directly for unit testing, but the canonical production
instance is held by `Toolbox` and injected into `DeQuienesClient`.
"""

from __future__ import annotations

import asyncio
import time


class TokenBucketSaturated(RuntimeError):
    """Raised when `TokenBucket.acquire` would wait longer than `max_wait_sec`.

    Callers see this when the queue ahead of them exceeds their patience
    budget. The bucket's internal `_next_slot` is *not* advanced in this
    case, so a TokenBucketSaturated raise is safe to retry with a longer
    `max_wait_sec` without losing a slot.
    """


class TokenBucket:
    """Atomic time-slot reservation token bucket.

    Singleton: one instance per process; wired via Toolbox. Every DeQuienes
    call goes through the process-singleton bucket; no code path may
    instantiate a second one or bypass `await bucket.acquire()`.

    Args:
      rate_per_sec: Maximum sustained rate. A value of `1.0` enforces
        one acquisition per second on average (the DeQuienes floor).
      max_wait_sec: Default wall-clock budget for each `acquire()` call.
        Individual calls can override via the per-call parameter.
    """

    def __init__(self, rate_per_sec: float, max_wait_sec: float = 30.0) -> None:
        if rate_per_sec <= 0:
            raise ValueError(f"rate_per_sec must be > 0, got {rate_per_sec}")
        self._gap = 1.0 / rate_per_sec
        self._default_max_wait = max_wait_sec
        # `_next_slot` is the earliest monotonic time at which a caller may
        # return from `acquire()`. We seed it to 0.0 so the very first
        # acquire on a fresh bucket is free.
        self._next_slot = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self, max_wait_sec: float | None = None) -> None:
        """Reserve the next time slot; sleep until it arrives.

        Raises:
          TokenBucketSaturated: if the required wait exceeds `max_wait_sec`
            (or the constructor default if the parameter is None).
        """
        budget = self._default_max_wait if max_wait_sec is None else max_wait_sec

        async with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next_slot - now)
            if wait > budget:
                raise TokenBucketSaturated(
                    f"token bucket saturated: would wait {wait:.3f}s > max_wait {budget:.3f}s",
                )
            # Atomic slot reservation — any subsequent caller sees the
            # already-advanced `_next_slot` and queues behind us.
            self._next_slot = max(now, self._next_slot) + self._gap

        # Sleep outside the lock so other callers can queue their
        # reservations in parallel. The computed `wait` is valid because
        # we captured it under the lock.
        if wait > 0:
            await asyncio.sleep(wait)

        # Observe wait time for Prometheus exposition. Keeping the import
        # lazy avoids a top-of-module cycle with obs.metrics
        # (which itself has no upward dependency on primitives). Failure
        # to record a metric must never break the hot path.
        try:
            from audit_agents.obs import metrics as _obs_metrics

            _obs_metrics.observe_token_bucket_wait(wait)
        except Exception:  # pragma: no cover - defensive only
            pass
