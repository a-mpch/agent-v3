"""Process-wide `Toolbox` — the dependency container every `@function_tool` reads.

Every DeQuienes call goes through a **single** `TokenBucket` instance. The
only approved construction site for that bucket is `build_toolbox` below.
Any other callsite would give DeQuienes N x 1 r/s traffic.
`tests/tools/test_invariant_i5.py::test_token_bucket_is_constructed_exactly_once`
greps `src/audit_agents/` for this and fails on any second match.

Toolbox is `@dataclass(frozen=True, slots=True)` so once wired it cannot
be mutated. Tools resolve dependencies via `ctx.context.<name>` — never
via module-level imports — so tests can swap in duck-typed fakes without
touching Postgres or httpx.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from audit_agents.connectors.alias_repo import AliasRepo
from audit_agents.connectors.chilecompra import ChilecompraRepo
from audit_agents.connectors.dequienes import DeQuienesClient
from audit_agents.connectors.dipres import DipresRepo
from audit_agents.connectors.facade import ConnectorFacade
from audit_agents.connectors.ministries import MinistriesRepo
from audit_agents.primitives import DiskCache, TokenBucket

if TYPE_CHECKING:
    from audit_agents.config import Settings


# DeQuienes ceiling is 1 request per second.
_DEQUIENES_RATE_PER_SEC: float = 1.0


@dataclass(frozen=True, slots=True)
class Toolbox:
    """Frozen container of the process-wide resources the tools consume.

    Immutability is deliberate: once `build_toolbox` has wired the bucket,
    pool, and cache references, nothing in-process may swap them. The
    tools read attributes by name; type hints are intentionally narrow so
    that drift in any dependency surfaces as a mypy error at the
    construction site, not a runtime AttributeError at tool call time.
    """

    chilecompra: ChilecompraRepo
    ministries: MinistriesRepo
    dipres: DipresRepo
    dequienes: DeQuienesClient
    dq_bucket: TokenBucket
    cache: DiskCache
    # Alias allow-list lookups run against the app DB pool, NOT
    # the DIPRES DSN. Optional so tests that build a partial toolbox
    # without an app pool don't need to construct an AliasRepo.
    alias_repo: AliasRepo | None = None
    # Mode-aware dispatch over the fixture / real connector
    # methods. Optional so legacy callers that hand-build a toolbox
    # (`tests/cli/test_start_wires_toolbox.py` and friends) keep
    # working; pipeline stages fall back to the legacy connector path
    # when ``facade is None``.
    facade: ConnectorFacade | None = None


def build_toolbox(
    settings: Settings | Any,
    *,
    app_pool: Any | None = None,
) -> Toolbox:
    """Build the process-wide Toolbox.

    This is the **only** approved place to construct the DeQuienes
    `TokenBucket`. Pools are created but not connected —
    `connect()` runs from the driver startup sequence, not here, so the
    factory stays synchronous and test-friendly.

    The `settings` argument is intentionally typed widely so tests can
    pass a `SimpleNamespace` without importing `pydantic_settings`.
    Production callers pass the real `Settings` instance.

    `app_pool` is the optional asyncpg Pool used to wire `alias_repo`.
    Production callers pass the app DB pool so the DIPRES tool can query the
    `dipres_supplier_aliases` allow-list on the correct container.
    Tests that don't exercise the DIPRES-tool-level filter can omit
    it — the toolbox will simply leave `alias_repo=None` and the
    tool wrapper will fall back to its "unknown → treat as
    mismatch" default.
    """
    dq_api_key_secret = settings.dequienes_api_key
    # `SecretStr` vs. plain string — tests pass a lightweight secret stub
    # exposing `get_secret_value()`. Fall back to `str()` for bare strings.
    if hasattr(dq_api_key_secret, "get_secret_value"):
        dq_api_key = dq_api_key_secret.get_secret_value()
    else:
        dq_api_key = str(dq_api_key_secret)

    # Auditors-reference default — `api.dequienes.cl` does NOT resolve; the
    # real host is `dequienes.cl/api`. See `dequienes.py::DQ_API_BASE`. The
    # settings default in `config.py` mirrors this; the `getattr` fallback
    # guards test harnesses that pass a `SimpleNamespace` without the field.
    from audit_agents.connectors.dequienes import DQ_API_BASE

    dq_base_url = getattr(settings, "dequienes_base_url", DQ_API_BASE)

    chilecompra = ChilecompraRepo(dsn=settings.chilecompra_dsn)
    ministries = MinistriesRepo(dsn=settings.ministries_dsn)
    dipres = DipresRepo(dsn=settings.dipres_dsn)
    dequienes = DeQuienesClient(base_url=dq_base_url, api_key=dq_api_key)

    # THE singleton — every DeQuienes tool MUST acquire on this instance.
    dq_bucket = TokenBucket(rate_per_sec=_DEQUIENES_RATE_PER_SEC)

    cache_root = getattr(settings, "cache_root", None)
    cache = DiskCache(root=Path(cache_root) if cache_root is not None else None)

    alias_repo = AliasRepo(app_pool) if app_pool is not None else None

    # Mode switch. Read from settings; default to "fixture" if the
    # settings stub doesn't expose the field (legacy test harnesses that
    # pass a SimpleNamespace without the new attribute). The raw value
    # is narrowed to the Literal mypy strictly requires — anything
    # outside {"fixture", "real"} falls back to "fixture" rather than
    # propagating an invalid Literal through the Toolbox.
    mode_raw: Any = getattr(settings, "audit_agents_mode", "fixture")
    mode: Literal["fixture", "real"] = "real" if mode_raw == "real" else "fixture"
    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode=mode,
    )

    return Toolbox(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        dequienes=dequienes,
        dq_bucket=dq_bucket,
        cache=cache,
        alias_repo=alias_repo,
        facade=facade,
    )
