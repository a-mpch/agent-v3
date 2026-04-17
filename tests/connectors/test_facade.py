"""``ConnectorFacade`` fixture/real dispatch tests.

The facade lives at ``audit_agents.connectors.facade`` and picks the
right connector method based on ``mode``. Fixture mode calls the
pre-existing synthetic-schema methods; real mode calls the live-schema
``*_real`` / ``list_providers_real`` / ``resolve_supplier_code`` path.

"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

# ---------------------------------------------------------------------------
# list_top_providers — fixture mode hits ChilecompraRepo.
# ---------------------------------------------------------------------------


async def test_facade_fixture_list_top_providers_calls_chilecompra() -> None:
    """Fixture mode: ``list_top_providers`` dispatches to ChilecompraRepo."""
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    chilecompra.list_top_providers = AsyncMock(return_value=["stub-result"])
    ministries = AsyncMock()
    ministries.list_providers_real = AsyncMock(return_value=["should-not-be-called"])
    dipres = AsyncMock()

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="fixture",
    )
    result = await facade.list_top_providers(year=2025, top_n=5)

    chilecompra.list_top_providers.assert_awaited_once_with(year=2025, top_n=5)
    ministries.list_providers_real.assert_not_awaited()
    assert result == ["stub-result"]
    assert facade.mode == "fixture"


# ---------------------------------------------------------------------------
# list_top_providers — real mode hits MinistriesRepo.list_providers_real.
# ---------------------------------------------------------------------------


async def test_facade_real_list_top_providers_calls_ministries_list_providers_real() -> None:
    """Real mode: ``list_top_providers`` dispatches to MinistriesRepo.list_providers_real."""
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    chilecompra.list_top_providers = AsyncMock(return_value=["should-not-be-called"])
    ministries = AsyncMock()
    ministries.list_providers_real = AsyncMock(return_value=["real-providers"])
    dipres = AsyncMock()

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="real",
    )
    result = await facade.list_top_providers(year=2025, top_n=10)

    ministries.list_providers_real.assert_awaited_once_with(period_year=2025, top_n=10)
    chilecompra.list_top_providers.assert_not_awaited()
    assert result == ["real-providers"]
    assert facade.mode == "real"


# ---------------------------------------------------------------------------
# get_provider_orders — fixture mode passes through to Chilecompra.
# ---------------------------------------------------------------------------


async def test_facade_fixture_get_orders_calls_chilecompra_get_provider_orders() -> None:
    """Fixture mode: ``get_provider_orders`` dispatches via the rut-keyed path."""
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    chilecompra.get_provider_orders = AsyncMock(return_value=["fixture-orders"])
    ministries = AsyncMock()
    dipres = AsyncMock()

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="fixture",
    )
    result = await facade.get_provider_orders(
        "79690660-K", fiscal_year=2025, limit=20, suspicious_only=True
    )

    chilecompra.get_provider_orders.assert_awaited_once_with(
        supplier_rut="79690660-K",
        year=2025,
        limit=20,
        suspicious_only=True,
    )
    ministries.resolve_supplier_code.assert_not_awaited()
    assert result == ["fixture-orders"]


# ---------------------------------------------------------------------------
# get_provider_orders — real mode uses the resolve_supplier_code bridge.
# ---------------------------------------------------------------------------


async def test_facade_real_get_orders_bridges_via_resolve_supplier_code() -> None:
    """Real mode: resolves RUT→supplier_code, then calls get_provider_orders_real."""
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    chilecompra.get_provider_orders_real = AsyncMock(return_value=["real-orders"])
    ministries = AsyncMock()
    ministries.resolve_supplier_code = AsyncMock(return_value="1799964")
    dipres = AsyncMock()

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="real",
    )
    result = await facade.get_provider_orders(
        "79690660-K", fiscal_year=2025, limit=25, suspicious_only=True
    )

    ministries.resolve_supplier_code.assert_awaited_once_with("79690660-K", period_year=2025)
    chilecompra.get_provider_orders_real.assert_awaited_once_with(
        "1799964",
        fiscal_year=2025,
        limit=25,
        suspicious_only=True,
    )
    chilecompra.get_provider_orders.assert_not_awaited()
    assert result == ["real-orders"]


# ---------------------------------------------------------------------------
# get_provider_orders — real mode + unresolved RUT → empty list, no call.
# ---------------------------------------------------------------------------


async def test_facade_real_get_orders_returns_empty_on_unresolved_rut() -> None:
    """Real mode: ``resolve_supplier_code`` returns None → empty orders list."""
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    chilecompra.get_provider_orders_real = AsyncMock(return_value=["should-not-run"])
    ministries = AsyncMock()
    ministries.resolve_supplier_code = AsyncMock(return_value=None)
    dipres = AsyncMock()

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="real",
    )
    result = await facade.get_provider_orders("99999999-9", fiscal_year=2025)

    ministries.resolve_supplier_code.assert_awaited_once()
    chilecompra.get_provider_orders_real.assert_not_awaited()
    assert result == []


# ---------------------------------------------------------------------------
# ubo_paths — dispatch by mode.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode,expected_method,other_method",
    [
        ("fixture", "ubo_paths_lookup", "ubo_paths_real"),
        ("real", "ubo_paths_real", "ubo_paths_lookup"),
    ],
)
async def test_facade_ubo_paths_fixture_vs_real(
    mode: str, expected_method: str, other_method: str
) -> None:
    """``ubo_paths`` dispatches to the correct MinistriesRepo method per mode."""
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    ministries = AsyncMock()
    setattr(ministries, expected_method, AsyncMock(return_value=["expected"]))
    setattr(ministries, other_method, AsyncMock(return_value=["unexpected"]))
    dipres = AsyncMock()

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode=mode,  # type: ignore[arg-type]
    )
    result = await facade.ubo_paths("79690660-K", max_depth=4)

    assert result == ["expected"]
    getattr(ministries, expected_method).assert_awaited_once()
    getattr(ministries, other_method).assert_not_awaited()


# ---------------------------------------------------------------------------
# family_conflicts — real mode asserts the hardcoded family/employee filter.
# ---------------------------------------------------------------------------


async def test_facade_family_conflicts_real_uses_link_types_family_employee() -> None:
    """Real mode: ``family_conflicts`` filters to family+employee link types only."""
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    ministries = AsyncMock()
    ministries.provider_alerts_real = AsyncMock(return_value=["alerts"])
    dipres = AsyncMock()

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="real",
    )
    result = await facade.family_conflicts("79690660-K", period_year=2025)

    ministries.provider_alerts_real.assert_awaited_once_with(
        provider_rut="79690660-K",
        period_year=2025,
        link_types=("family", "employee"),
    )
    assert result == ["alerts"]


# ---------------------------------------------------------------------------
# transfers_by_counterpart — real mode passes args through correctly.
# ---------------------------------------------------------------------------


async def test_facade_transfers_by_counterpart_real_signature() -> None:
    """Real mode forwards counterpart_rut + fiscal_year + limit to the *_real method."""
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    ministries = AsyncMock()
    dipres = AsyncMock()
    dipres.get_transfers_by_counterpart_real = AsyncMock(return_value=["xfers"])
    dipres.get_transfers_by_counterpart = AsyncMock(return_value=["should-not-be-called"])

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="real",
    )
    result = await facade.transfers_by_counterpart("79690660-K", fiscal_year=2025, limit=15)

    dipres.get_transfers_by_counterpart_real.assert_awaited_once_with(
        counterpart_rut="79690660-K",
        fiscal_year=2025,
        limit=15,
    )
    dipres.get_transfers_by_counterpart.assert_not_awaited()
    assert result == ["xfers"]


# ---------------------------------------------------------------------------
# ``transfer_mismatches`` in real mode must NOT fan out to every row
# when supplier_name is empty. Pre-fix ``payment_recipient_name ILIKE '%%'``
# matched every row, so the LLM reasoned over 30 unrelated procurement
# rows and produced nonsense findings.
# ---------------------------------------------------------------------------


async def test_transfer_mismatches_real_empty_name_returns_empty() -> None:
    """Empty ``supplier_name`` in real mode must short-circuit to ``[]``.

    Otherwise ``ILIKE '%' || '' || '%'`` matches every row in
    ``fact_og2_procurement`` and the stage layer feeds 30 unrelated
    rows to the LLM. Fixture behaviour is untouched (fixture mode has
    a RUT-keyed SQL path).
    """
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    ministries = AsyncMock()
    dipres = AsyncMock()
    dipres.get_procurement_by_supplier_real = AsyncMock(
        return_value=["should-not-run-with-empty-name"]
    )

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="real",
    )
    result = await facade.transfer_mismatches("79690660-K", fiscal_year=2025, supplier_name="")

    dipres.get_procurement_by_supplier_real.assert_not_awaited()
    assert result == []


async def test_transfer_mismatches_real_escapes_wildcards() -> None:
    """Supplier-name wildcards (``%``, ``_``, ``\\``) must be escaped before ILIKE.

    An attacker-controlled or accidentally-malformed name shouldn't let
    a pattern match rows it has no business matching. We pass a name
    that contains every wildcard meta-character and assert the facade
    forwards an ESCAPED form to the underlying method.
    """
    from audit_agents.connectors.facade import ConnectorFacade

    chilecompra = AsyncMock()
    ministries = AsyncMock()
    dipres = AsyncMock()
    dipres.get_procurement_by_supplier_real = AsyncMock(return_value=["ok"])

    facade = ConnectorFacade(
        chilecompra=chilecompra,
        ministries=ministries,
        dipres=dipres,
        mode="real",
    )
    # Name with every wildcard + a backslash.
    raw_name = r"ACME%_\SPA"
    await facade.transfer_mismatches(
        "79690660-K",
        fiscal_year=2025,
        supplier_name=raw_name,
    )

    call_kwargs = dipres.get_procurement_by_supplier_real.await_args.kwargs
    forwarded = call_kwargs["supplier_name"]
    # Backslash must precede every wildcard char so ILIKE sees a literal.
    assert "\\%" in forwarded
    assert "\\_" in forwarded
    assert "\\\\" in forwarded
    # And the literal letters are still present (we didn't drop them).
    assert "ACME" in forwarded
    assert "SPA" in forwarded


# ---------------------------------------------------------------------------
# Silence unused-import warnings under strict lint.
# ---------------------------------------------------------------------------

_ = Decimal  # pragma: no cover
