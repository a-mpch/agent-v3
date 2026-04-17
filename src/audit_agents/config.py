"""Settings + canonical model registry.

Two concerns live here, both pure-stdlib + filesystem (no network):

1. `Settings` — pydantic-settings model that parses `.env` + process env.
    SecretStr-wraps the two LLM / UBO keys, carries resource-limit defaults,
    and keeps tracing off by default.

2. `model_for(role)` — resolves a role name to its `ModelConfig` by
   reading `config/models.yaml` at repo root (cached via lru_cache).
   Applies the `pricing_overrides` block so LiteLLM's `completion_cost()`
   and our own cost meter agree.

Seven MVP roles live in `VALID_ROLES`. No inline model id strings exist
anywhere in `src/` — the canonical `litellm/xai/grok-4.20-reasoning`
string appears only in `config/models.yaml`.
"""

from __future__ import annotations

import os
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ---------------------------------------------------------------------------
# Roles. Seven total — three council seats share one base
# model, three stage agents (order_analyzer / ubo_researcher / dipres_xref),
# plus the summarizer. Frozenset so downstream guards can `role in VALID_ROLES`
# as an O(1) check without accidentally mutating.
# ---------------------------------------------------------------------------

VALID_ROLES: frozenset[str] = frozenset(
    {
        "order_analyzer",
        "ubo_researcher",
        "dipres_xref",
        "council_contrarian",
        "council_multiperspective",
        "council_strategic",
        "summarizer",
    }
)


# ---------------------------------------------------------------------------
# Config objects.
# ---------------------------------------------------------------------------


class ModelPricing(BaseModel):
    """Per-million-token pricing used by the cost meter.

    Values come from `pricing_overrides` in `config/models.yaml`. The
    LiteLLM pricing table does not carry an entry for this alias, so we
    register one explicitly.
    """

    model_config = ConfigDict(frozen=True)

    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cache_read_per_mtok: Decimal | None = None


class ModelConfig(BaseModel):
    """Resolved per-role model settings.

    `litellm_model_id` always carries the `litellm/` prefix. The Agents SDK
    uses that prefix to route through the LiteLLM adapter; for direct
    `LitellmModel(...)` construction the caller strips the prefix via
    `model_id_for_litellm()`.
    """

    model_config = ConfigDict(frozen=True)

    role: str
    litellm_model_id: str
    temperature: float
    max_output_tokens: int
    prompt_version: str
    pricing: ModelPricing | None = None


# ---------------------------------------------------------------------------
# Settings.
# ---------------------------------------------------------------------------


class Settings(BaseSettings):
    """Process-wide configuration parsed from env / `.env`.

    Required keys fail loudly if absent; optional fields use conservative
    defaults. `audit_agents_tracing` is a bool and OFF by default so raw
    RUTs never leak through the OpenAI trace dashboard.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Required -------------------------------------------------------
    xai_api_key: SecretStr
    dequienes_api_key: SecretStr
    chilecompra_dsn: str
    ministries_dsn: str
    # Some environments expose only `DIPRES_DB_URL`. `AliasChoices` lets
    # either name satisfy the field; the canonical `DIPRES_DSN` still wins
    # when both are set because pydantic resolves aliases in declaration order.
    dipres_dsn: str = Field(
        validation_alias=AliasChoices("dipres_dsn", "dipres_db_url"),
    )

    @field_validator("dipres_dsn", mode="before")
    @classmethod
    def _dipres_dsn_empty_fallback_and_reject(cls, value: object) -> object:
        """Handle empty ``DIPRES_DSN`` + populated ``DIPRES_DB_URL``.

        Pydantic's ``AliasChoices`` treats an empty env var as "present",
        so the canonical alias silently beats the ``DIPRES_DB_URL``
        fallback when layered environment files expose both names. The validator:

          1. If the resolved value is a non-empty string, pass it through.
          2. If the resolved value is empty AND ``DIPRES_DB_URL`` is
             populated in the environment, transparently substitute the
             alias value (matches the layered-file intent).
          3. Otherwise raise a ``ValueError`` with an actionable message
             pointing to ``DIPRES_DB_URL``.

        ``mode='before'`` runs the validator on the raw alias-resolved
        value, not the coerced field value — necessary because pydantic
        won't give a type-hook on ``str`` a chance to rewrite the value
        otherwise.
        """
        if isinstance(value, str) and value:
            return value
        # Empty or non-string → try the alias env var as a direct fallback.
        # ``os.environ`` is the source of truth because pydantic's own
        # alias resolver already consulted env; we re-check so the
        # test-monkeypatched env works in both directions.
        alias_value = os.environ.get("DIPRES_DB_URL")
        if alias_value:
            return alias_value
        raise ValueError(
            "DIPRES_DSN must not be empty. Set DIPRES_DB_URL via "
            "/etc/dipres-mcp/db.env layering, or set a non-empty "
            "DIPRES_DSN directly."
        )

    # --- DeQuienes endpoint ---------------------------------------------
    # `build_toolbox` previously resolved this with a `getattr` default so
    # test Settings stubs didn't need to expose it. Now a first-class
    # field so `AUDIT_AGENTS_DEQUIENES_BASE_URL` / `DEQUIENES_BASE_URL`
    # overrides work from `.env` without code changes.
    #
    # Default matches the auditors-reference (`dq_data.rs::DQ_API_BASE`).
    # `api.dequienes.cl` does NOT resolve in DNS; the working host is
    # `dequienes.cl/api`. Override via
    # `DEQUIENES_BASE_URL=...` when hitting a staging/local mirror.
    dequienes_base_url: str = "https://dequienes.cl/api"

    # --- Optional DSN overrides ----------------------------------------
    # Auditor read path rides on a SELECT-only role. The `results` CLI opens
    # its pool via `reader_dsn` when set, so a misbehaving JOIN or a bug that
    # tries to INSERT audit_results cannot sneak through an elevated connection.
    # When unset the CLI falls back to `audit_agents_app_dsn` / `chilecompra_dsn`.
    audit_agents_reader_dsn: str | None = None
    audit_agents_app_dsn: str | None = None

    # --- Tracing opt-in --------------------------------------------------
    audit_agents_tracing: bool = False

    # --- Real-data switch -----------------------------------------------
    # Selects connector behaviour across the pipeline + CLI. Defaults to
    # ``fixture`` so existing smoke runs stay stable. The CLI's ``--mode``
    # flag overrides this at invocation time.
    #
    # ``fixture`` = pytest-postgresql schemas + synthetic data.
    # ``real``    = externally supplied live DSNs (``ministries.providers`` bridge,
    # ``chilecompra.purchase_orders`` by supplier_code, DIPRES audit_2026
    # tables).
    audit_agents_mode: Literal["fixture", "real"] = "fixture"

    # --- DeQuienes mock mode (deploy smoke-test shortcut) ---------------
    # When true, `DeQuienesClient` returns canned empty responses for
    # every endpoint and makes zero HTTP requests. This is the path the
    # Docker Compose smoke test uses — the container has no real API
    # key, and the MVP can still exercise enqueue/drain/pipeline end-
    # to-end against the mocked UBO layer. Production deployments must
    # leave this unset (the reader confirms by grepping for the
    # single-shot WARNING emitted by `DeQuienesClient.__init__`).
    dequienes_mock: bool = False

    # --- Resource-limit defaults ----------------------------------------
    daily_cap_usd: Decimal = Field(default=Decimal("100"))
    per_provider_cap_usd: Decimal = Field(default=Decimal("1.50"))
    max_orders_into_prompt: int = 30
    max_dq_calls_per_provider: int = 40
    max_council_turns_per_round: int = 4
    pipeline_timeout_secs: int = 900
    max_token_budget_per_provider: int = 200_000
    max_parallel_workers: int = 6
    stage_lease_seconds: int = 900

    # Wall-clock ceiling on the CLI's `_run_async` thread-shim `Thread.join()`.
    # 3600s is generous enough for a full enqueue/drain cycle on the default
    # worker pool while still being a hard ceiling.
    cli_async_timeout_seconds: int = 3600


# ---------------------------------------------------------------------------
# models.yaml loader.
# ---------------------------------------------------------------------------


def _default_models_yaml_path() -> Path:
    """Repo-root `config/models.yaml`.

    `src/audit_agents/config.py` → repo root is two `.parent`s up from
    `src/audit_agents/`, so three from this file.
    """
    return Path(__file__).resolve().parent.parent.parent / "config" / "models.yaml"


def _apply_pricing_override(
    role_name: str,
    raw_role: dict[str, Any],
    pricing_overrides: dict[str, dict[str, Any]],
) -> ModelPricing | None:
    """Resolve the pricing block for a single role.

    Precedence:
      1. an inline `pricing:` dict on the role itself;
      2. a `pricing_overrides` entry keyed by the *unprefixed* model id
         (the LiteLLM pricing-table convention — `xai/grok-...` not
         `litellm/xai/grok-...`).
    """
    inline = raw_role.get("pricing")
    if inline is not None:
        return ModelPricing.model_validate(inline)

    model_id = raw_role["litellm_model_id"]
    lookup_key = model_id.removeprefix("litellm/")
    override = pricing_overrides.get(lookup_key)
    if override is None:
        return None
    return ModelPricing.model_validate(override)


@lru_cache(maxsize=1)
def load_models_config(path: Path | None = None) -> dict[str, ModelConfig]:
    """Parse `config/models.yaml` → `{role: ModelConfig}`.

    Cached for the lifetime of the process. Pass `path=` only in tests or
    when pointing at a fixture file. Raises `FileNotFoundError` if the
    YAML is absent and `KeyError` if a declared role is missing any of
    the canonical fields.
    """
    resolved_path = path if path is not None else _default_models_yaml_path()
    with resolved_path.open("r", encoding="utf-8") as fh:
        raw: dict[str, Any] = yaml.safe_load(fh) or {}

    pricing_overrides: dict[str, dict[str, Any]] = raw.get("pricing_overrides", {}) or {}
    roles_block: dict[str, dict[str, Any]] = raw.get("roles", {}) or {}

    result: dict[str, ModelConfig] = {}
    for role_name, raw_role in roles_block.items():
        pricing = _apply_pricing_override(role_name, raw_role, pricing_overrides)
        result[role_name] = ModelConfig(
            role=role_name,
            litellm_model_id=raw_role["litellm_model_id"],
            temperature=float(raw_role.get("temperature", 0.0)),
            max_output_tokens=int(raw_role.get("max_output_tokens", 4096)),
            prompt_version=str(raw_role.get("prompt_version", "v1")),
            pricing=pricing,
        )
    return result


def model_for(role: str) -> ModelConfig:
    """Return the `ModelConfig` for `role` or raise KeyError.

    `role` must be a member of `VALID_ROLES`; the check happens here
    rather than in each caller so `guards.py` / the agent factory can
    rely on a single error surface.
    """
    if role not in VALID_ROLES:
        raise KeyError(f"unknown role {role!r}; valid roles: {sorted(VALID_ROLES)}")
    configs = load_models_config()
    try:
        return configs[role]
    except KeyError as exc:
        # Valid role, but YAML didn't declare it — config-file drift.
        raise KeyError(
            f"role {role!r} is a valid role but not declared in config/models.yaml"
        ) from exc


# ---------------------------------------------------------------------------
# Direct-construction helper — strips the `litellm/` prefix the Agents SDK
# uses for string-based routing so `LitellmModel(model=...)` accepts the id.
# Lives here (not in `agents.py`) so the routing-prefix string exists in
# exactly one module. The AST test in `tests/agents/test_no_inline_models.py`
# enforces that no model-id fragments appear in `agents.py`.
# ---------------------------------------------------------------------------


_LITELLM_ROUTING_PREFIX = "litellm/"


def model_id_for_litellm(role: str) -> str:
    """Return the unprefixed model id for direct `LitellmModel` construction."""
    cfg = model_for(role)
    return cfg.litellm_model_id.removeprefix(_LITELLM_ROUTING_PREFIX)
