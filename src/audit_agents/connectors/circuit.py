"""Circuit breaker helper.

The DeQuienes connector records a failure sample for every 5xx response
it observes (*not* 429 — 429 is retried by the httpx layer and does not
count as a circuit-opening failure). When three failure samples land
inside a 3-minute sliding window, the breaker opens for 60 seconds; the
next call after that window is a half-open probe. Success closes the
breaker, failure re-opens it for another 60 seconds.

State machine:

    CLOSED ──(3 failures in window)──▶ OPEN
      ▲                                 │
      │                                 │ (open_secs elapsed)
      │                                 ▼
      └──(probe succeeds)── HALF_OPEN ──(probe fails)──▶ OPEN

Time source is the module-level `monotonic` symbol. Tests can either
monkey-patch it (if they have a handle to the *same* module instance the
breaker was constructed against) or pass a custom `clock` callable into
the constructor. The constructor-injection path is the robust one — it
survives the sys.modules-purging network-isolation test, which
otherwise leaves stale module references in the dequenes client.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from enum import StrEnum
from time import monotonic

__all__ = ["CircuitBreaker", "CircuitState", "monotonic"]


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Small, process-local circuit breaker.

    Thread-safety: not thread-safe. The DeQuienes client uses it from a
    single asyncio event loop.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        window_secs: float = 180.0,
        open_secs: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._threshold = failure_threshold
        self._window = window_secs
        self._open = open_secs
        # `clock or (lambda: monotonic())` — wrap in a lambda so tests that
        # monkeypatch the module-level `monotonic` also win.
        self._clock: Callable[[], float] = clock if clock is not None else (lambda: monotonic())
        self._failures: deque[float] = deque()
        self._state = CircuitState.CLOSED
        self._opened_at: float | None = None

    # ----- state queries -------------------------------------------------

    @property
    def state(self) -> CircuitState:
        return self._state

    def allow(self) -> bool:
        """Return True if the caller may dispatch upstream.

        Transitions OPEN → HALF_OPEN when `open_secs` has elapsed. A
        HALF_OPEN state allows a single probe call; the outcome is
        reported via `record_success` / `record_failure`.
        """
        if self._state == CircuitState.CLOSED:
            return True
        if self._state == CircuitState.OPEN:
            assert self._opened_at is not None
            if self._clock() - self._opened_at >= self._open:
                self._state = CircuitState.HALF_OPEN
                return True
            return False
        # HALF_OPEN: one probe in flight — don't admit more until the
        # outcome is reported. The DeQuienes client never calls `allow()`
        # twice in parallel (single-flight upstream by construction).
        return False

    # ----- outcome reporting --------------------------------------------

    def record_success(self) -> None:
        # Any success fully closes the breaker and forgets prior failures.
        self._failures.clear()
        self._opened_at = None
        self._state = CircuitState.CLOSED

    def record_failure(self) -> None:
        now = self._clock()
        self._failures.append(now)
        # Evict samples that slid out of the window.
        cutoff = now - self._window
        while self._failures and self._failures[0] < cutoff:
            self._failures.popleft()

        if self._state == CircuitState.HALF_OPEN:
            # Probe failed — re-open and reset the timer.
            self._opened_at = now
            self._state = CircuitState.OPEN
            return

        if len(self._failures) >= self._threshold:
            self._opened_at = now
            self._state = CircuitState.OPEN
