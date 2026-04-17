"""Typed connector exceptions.

The connector layer surfaces four stable names:

- `ConnectorError`: base for everything in this package.
- `UpstreamWriteAttempted`: raised when any *upstream* Repo path attempts
  INSERT/UPDATE/DELETE. The database-layer read-only gate rejects the
  statement first (asyncpg raises `ReadOnlySQLTransactionError`); this
  typed wrapper exists so callers can `except UpstreamWriteAttempted`
  regardless of which upstream they hit.
- `CircuitOpenError`: DeQuienes circuit breaker is open; the call was
  NOT dispatched to the network.
- `RateLimitedError`: DeQuienes returned 429 *after* the retry budget
  was exhausted. Distinct from a transient 429 that retries recover
  from — those never surface.
"""

from __future__ import annotations


class ConnectorError(Exception):
    """Base for every typed exception raised by the connector layer."""


class UpstreamWriteAttempted(ConnectorError):
    """A write was attempted against a read-only upstream."""


class CircuitOpenError(ConnectorError):
    """DeQuienes circuit breaker is open — call was short-circuited."""


class RateLimitedError(ConnectorError):
    """DeQuienes returned 429 and the retry budget has been exhausted."""


class DeQuienesHTTPError(ConnectorError):
    """A 4xx from DeQuienes that isn't the /entity/ 404 sentinel or 429.

    Previously the client would re-raise ``httpx.HTTPStatusError``
    directly; callers had to ``except httpx.HTTPStatusError`` and peek
    at ``exc.response.status_code`` to route it. This typed wrapper
    gives callers a typed connector-layer exception, so they can just
    ``except DeQuienesHTTPError``.

    Attributes:
        status_code: HTTP status (400-499, never 404 for /entity/, never 429).
        method: HTTP method that triggered it (``GET`` / ``POST``).
        path: URL path (no base).
        body: Truncated response body (first 200 chars) for log hints.
    """

    def __init__(self, status_code: int, method: str, path: str, body: str) -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.body = body
        super().__init__(f"DeQuienes {method} {path} returned {status_code}: {body[:200]}")
