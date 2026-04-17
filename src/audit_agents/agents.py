"""Agent factories.

Seven factory functions, one per role. Each takes a `Toolbox` and returns
a fully-configured `agents.Agent`. Construction is **pure** — no sockets,
no network calls, no side effects beyond reading a prompt-template file
and the canonical model registry. The SDK binds an LLM client lazily on
first `Runner.run`, so the factory layer never touches the wire.

Every agent in this module resolves its model via `_llm("<role>")`, which defers to
`config.model_id_for_litellm(role)`. **No model-id fragments appear in
this file** — not even as docstring prose. The AST test
`tests/agents/test_no_inline_models.py` walks every string constant in
this module and fails the build on any match.

Tool subsets:

  order_analyzer        -> 4 ChileCompra tools
  ubo_researcher        -> 2 ministries + 6 DeQuienes + 1 resolver = 9
  dipres_xref           -> 1 ChileCompra + 2 DIPRES = 3
  council_*  (x3)       -> 0 tools, reasoning-only layer
  summarizer            -> 0 tools, pure synthesis

Council personas are additionally wired with the verbatim system prompts from
`prompts/personas.py`. Non-council agents load their
instructions from `prompts/<role>.v1.txt`; bumping a prompt is a file
rename (v1 -> v2) so that `audit_results.prompt_versions` tracks the
change automatically.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from agents import Agent, ModelSettings, Tool
from agents.extensions.models.litellm_model import LitellmModel

from audit_agents.config import Settings, model_for, model_id_for_litellm
from audit_agents.prompts.personas import (
    COUNCIL_CONTRARIAN_SYSTEM_PROMPT,
    COUNCIL_MULTIPERSPECTIVE_SYSTEM_PROMPT,
    COUNCIL_STRATEGIC_SYSTEM_PROMPT,
)
from audit_agents.schemas import (
    CouncilOpinion,
    OrderAnalysis,
    ProviderProfile,
    Severity,
    TransferReport,
    UboReport,
)
from audit_agents.toolbox import Toolbox
from audit_agents.tools.chilecompra import (
    chilecompra_anomaly_candidates,
    chilecompra_get_provider_orders,
    chilecompra_get_provider_tenders,
    chilecompra_list_top_providers,
)
from audit_agents.tools.dequienes import (
    dq_assets,
    dq_diario_search,
    dq_entity,
    dq_legal_events,
    dq_paths,
    dq_relationships,
)
from audit_agents.tools.dipres import (
    dipres_get_transfer_mismatches,
    dipres_get_transfers_by_counterpart,
)
from audit_agents.tools.ministries import (
    family_network_check_conflict,
    ubo_paths_lookup,
)
from audit_agents.tools.supplier_rut import resolve_supplier_rut

# temperature=0 for every agent; per-role max_tokens lives in the canonical registry.
_DETERMINISTIC = ModelSettings(temperature=0)

_PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


# ---------------------------------------------------------------------------
# Model + prompt resolution.
# ---------------------------------------------------------------------------


def _llm(role: str) -> LitellmModel:
    """Resolve the model object for `role` from the canonical registry.

    Delegates to `config.model_id_for_litellm(role)` for the unprefixed id
    and to `Settings()` for the API key. Network traffic happens on first
    `Runner.run`, never here. Tests prove this by installing a
    `socket.socket` kill-switch around the factory call.
    """
    unprefixed = model_id_for_litellm(role)
    settings = _load_settings()
    return LitellmModel(
        model=unprefixed,
        api_key=settings.xai_api_key.get_secret_value(),
    )


@lru_cache(maxsize=1)
def _load_settings() -> Settings:
    """One-shot Settings load, memoised so agent construction is cheap."""
    return Settings()  # type: ignore[call-arg]


def _load_prompt(role: str) -> str:
    """Read `prompts/<role>.v<N>.txt` where N comes from the registry.

    Keeping the version in the registry and the filename means a prompt
    bump is a two-line change: rename the file, update
    `config/models.yaml`. The llm_cache keys off `prompt_version`, so an
    in-place edit would silently serve stale cache entries -- keep this
    lock-step invariant.
    """
    version = model_for(role).prompt_version
    path = _PROMPTS_DIR / f"{role}.{version}.txt"
    return path.read_text(encoding="utf-8").strip()


# ---------------------------------------------------------------------------
# Factories.
# ---------------------------------------------------------------------------


def order_analyzer(tb: Toolbox) -> Agent[Toolbox]:
    """Stage 1: ChileCompra tools, output=OrderAnalysis."""
    del tb  # Tools read `ctx.context` at invocation; no closure state needed.
    tools: list[Tool] = [
        chilecompra_list_top_providers,
        chilecompra_get_provider_orders,
        chilecompra_get_provider_tenders,
        chilecompra_anomaly_candidates,
    ]
    return Agent[Toolbox](
        name="order_analyzer",
        instructions=_load_prompt("order_analyzer"),
        model=_llm("order_analyzer"),
        model_settings=_DETERMINISTIC,
        tools=tools,
        output_type=OrderAnalysis,
    )


def ubo_researcher(tb: Toolbox) -> Agent[Toolbox]:
    """Stage 2: ministries, DeQuienes, and resolver tools."""
    del tb
    tools: list[Tool] = [
        ubo_paths_lookup,
        family_network_check_conflict,
        dq_entity,
        dq_relationships,
        dq_paths,
        dq_legal_events,
        dq_assets,
        dq_diario_search,
        resolve_supplier_rut,
    ]
    return Agent[Toolbox](
        name="ubo_researcher",
        instructions=_load_prompt("ubo_researcher"),
        model=_llm("ubo_researcher"),
        model_settings=_DETERMINISTIC,
        tools=tools,
        output_type=UboReport,
    )


def dipres_xref(tb: Toolbox) -> Agent[Toolbox]:
    """Stage 3: ChileCompra and DIPRES tools, output=TransferReport."""
    del tb
    tools: list[Tool] = [
        chilecompra_get_provider_orders,
        dipres_get_transfers_by_counterpart,
        dipres_get_transfer_mismatches,
    ]
    return Agent[Toolbox](
        name="dipres_xref",
        instructions=_load_prompt("dipres_xref"),
        model=_llm("dipres_xref"),
        model_settings=_DETERMINISTIC,
        tools=tools,
        output_type=TransferReport,
    )


def _council_agent(role: str, name: str, system_prompt: str) -> Agent[Toolbox]:
    """Shared council factory -- zero tools, persona prompt verbatim.

    All three council members share the same base model (ADR-001).
    Differentiation is 100% in the system prompt. Council agents are
    reasoning-only and use zero tools.
    """
    return Agent[Toolbox](
        name=name,
        instructions=system_prompt,
        model=_llm(role),
        model_settings=_DETERMINISTIC,
        tools=[],
        output_type=CouncilOpinion,
    )


def council_contrarian(tb: Toolbox) -> Agent[Toolbox]:
    """Council member Johannes -- contrarian persona."""
    del tb
    return _council_agent(
        role="council_contrarian",
        name="council_contrarian",
        system_prompt=COUNCIL_CONTRARIAN_SYSTEM_PROMPT,
    )


def council_multiperspective(tb: Toolbox) -> Agent[Toolbox]:
    """Council member Alex Rivera -- multi-perspective persona."""
    del tb
    return _council_agent(
        role="council_multiperspective",
        name="council_multiperspective",
        system_prompt=COUNCIL_MULTIPERSPECTIVE_SYSTEM_PROMPT,
    )


def council_strategic(tb: Toolbox) -> Agent[Toolbox]:
    """Council member Ava Sterling -- strategic persona."""
    del tb
    return _council_agent(
        role="council_strategic",
        name="council_strategic",
        system_prompt=COUNCIL_STRATEGIC_SYSTEM_PROMPT,
    )


def summarizer(tb: Toolbox, *, job_id: int | None = None) -> Agent[Toolbox]:
    """Stage 5: zero tools, output=ProviderProfile.

    When `job_id` is supplied, the `{{job_id}}` token in the prompt
    template's EvidenceRef example locators is substituted with the
    concrete value. Without this binding the LLM copied the template
    verbatim into every emitted locator, breaking the auditor-CLI
    locator resolver (Fix 1 of the anti-hallucination sweep).
    """
    del tb
    instructions = _load_prompt("summarizer")
    if job_id is not None:
        instructions = instructions.replace("{{job_id}}", str(job_id))
    return Agent[Toolbox](
        name="summarizer",
        instructions=instructions,
        model=_llm("summarizer"),
        model_settings=_DETERMINISTIC,
        tools=[],
        output_type=ProviderProfile,
    )


# Keep Severity re-exported for Phase-6 council runner imports without
# forcing a cross-module refactor when `council/runner.py` lands.
_ = Severity


__all__ = [
    "_llm",
    "council_contrarian",
    "council_multiperspective",
    "council_strategic",
    "dipres_xref",
    "order_analyzer",
    "summarizer",
    "ubo_researcher",
]
