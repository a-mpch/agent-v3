"""`audit-agents results --severity S --year Y --format {md|json}` tests.

Auditor read API. Output MUST:

* Group by severity (markdown headings per severity bucket).
* For each provider row: header line with raw `supplier_rut`
  + severity; the summarizer narrative; and one bullet per EvidenceRef
  showing the `locator` string AND the resolved JSON fragment.
* Filter by `--severity` and `--year`.
* JSON format returns a valid JSON array matching the filter.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

import asyncpg
import pytest
from click.testing import CliRunner


async def _seed_results_with_evidence(app_pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    critical_rut = "11222333-4"
    low_rut = "55666777-8"

    async with app_pool.acquire() as conn:
        # Create provider_jobs rows so pipeline_state has a parent (FK).
        crit_job_id = await conn.fetchval(
            "INSERT INTO provider_jobs "
            "(audit_run_id, supplier_rut, fiscal_year, priority, status) "
            "VALUES ($1, $2, $3, $4, 'done') RETURNING id",
            run_id,
            critical_rut,
            2025,
            5,
        )
        low_job_id = await conn.fetchval(
            "INSERT INTO provider_jobs "
            "(audit_run_id, supplier_rut, fiscal_year, priority, status) "
            "VALUES ($1, $2, $3, $4, 'done') RETURNING id",
            run_id,
            low_rut,
            2025,
            5,
        )

        # Seed pipeline_state for the `orders` stage — evidence the locator
        # will resolve against.
        orders_doc = {
            "supplier_rut": critical_rut,
            "fiscal_year": 2025,
            "total_orders_reviewed": 4,
            "flagged": [
                {
                    "order_id": "OC-2025-0777",
                    "flag_codes": ["unit_price_outlier"],
                    "reasoning": "250% higher than category median",
                    "confidence": 0.9,
                }
            ],
        }
        await conn.execute(
            "INSERT INTO pipeline_state (job_id, stage_name, output_json, dollars) "
            "VALUES ($1, $2, $3::jsonb, $4)",
            crit_job_id,
            "orders",
            json.dumps(orders_doc),
            Decimal("0.02"),
        )

        # Summarizer profile with an EvidenceRef whose locator points at the
        # orders row we just seeded.
        crit_profile = {
            "supplier_rut": critical_rut,
            "supplier_name": "Proveedor Crítico SpA",
            "fiscal_year": 2025,
            "aggregate_severity": "CRITICAL",
            "narrative": (
                "Supplier ha recibido OCs con precios unitarios muy por "
                "encima de la mediana de la categoría."
            ),
            "evidence_refs": [
                {
                    "kind": "order",
                    "stage": "orders",
                    "locator": f"pipeline_state[job={crit_job_id}, stage=orders]"
                    ".flagged[0].order_id",
                }
            ],
            "recommended_actions": ["Auditoria manual inmediata"],
        }
        await conn.execute(
            "INSERT INTO audit_results "
            "(audit_run_id, supplier_rut, fiscal_year, aggregate_severity, "
            " profile_json, provider_profile, total_dollars, note) "
            "VALUES ($1, $2, $3, 'CRITICAL', $4::jsonb, $4::jsonb, $5, NULL)",
            run_id,
            critical_rut,
            2025,
            json.dumps(crit_profile),
            Decimal("0.12"),
        )

        low_profile = {
            "supplier_rut": low_rut,
            "supplier_name": "Proveedor Tranquilo Ltda",
            "fiscal_year": 2025,
            "aggregate_severity": "LOW",
            "narrative": "Sin hallazgos materiales.",
            "evidence_refs": [],
            "recommended_actions": [],
        }
        await conn.execute(
            "INSERT INTO audit_results "
            "(audit_run_id, supplier_rut, fiscal_year, aggregate_severity, "
            " profile_json, provider_profile, total_dollars, note) "
            "VALUES ($1, $2, $3, 'LOW', $4::jsonb, $4::jsonb, $5, NULL)",
            run_id,
            low_rut,
            2025,
            json.dumps(low_profile),
            Decimal("0.08"),
        )

        # Also seed a wrong-year row to prove --year filters.
        wrong_year_profile = dict(crit_profile)
        wrong_year_profile["fiscal_year"] = 2024
        wrong_year_profile["narrative"] = "otra temporada"
        await conn.execute(
            "INSERT INTO audit_results "
            "(audit_run_id, supplier_rut, fiscal_year, aggregate_severity, "
            " profile_json, provider_profile, total_dollars, note) "
            "VALUES ($1, $2, $3, 'CRITICAL', $4::jsonb, $4::jsonb, $5, NULL)",
            run_id,
            "99999999-9",
            2024,
            json.dumps(wrong_year_profile),
            Decimal("0.08"),
        )

        _ = low_job_id  # seeded for completeness


@pytest.mark.usefixtures("override_cli_dsns")
async def test_results_markdown_emits_critical_and_evidence(
    app_pool: asyncpg.Pool,
) -> None:
    from audit_agents.cli import main as cli_main

    await _seed_results_with_evidence(app_pool)

    runner = CliRunner()
    result = runner.invoke(
        cli_main,
        ["results", "--severity", "CRITICAL", "--year", "2025", "--format", "md"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    out = result.output

    # Raw RUT present; masking would break auditor output.
    assert "11222333-4" in out, out
    # Severity grouping present.
    assert "CRITICAL" in out
    # Narrative preserved.
    assert "precios unitarios" in out
    # Evidence-ref locator present + resolved.
    assert "pipeline_state[job=" in out
    assert "stage=orders" in out
    assert "OC-2025-0777" in out, "resolved locator value must appear in md output"

    # The LOW supplier must NOT appear under --severity CRITICAL.
    assert "55666777-8" not in out, "severity filter failed"
    # Wrong-year CRITICAL row must be filtered out.
    assert "99999999-9" not in out, "year filter failed"


@pytest.mark.usefixtures("override_cli_dsns")
async def test_results_json_format_returns_array(app_pool: asyncpg.Pool) -> None:
    from audit_agents.cli import main as cli_main

    await _seed_results_with_evidence(app_pool)

    runner = CliRunner()
    result = runner.invoke(
        cli_main,
        ["results", "--severity", "CRITICAL", "--year", "2025", "--format", "json"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    # Output must parse as JSON.
    parsed = json.loads(result.output)
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0]["supplier_rut"] == "11222333-4"
    assert parsed[0]["aggregate_severity"] == "CRITICAL"


@pytest.mark.usefixtures("override_cli_dsns")
async def test_results_low_severity_filter(app_pool: asyncpg.Pool) -> None:
    from audit_agents.cli import main as cli_main

    await _seed_results_with_evidence(app_pool)

    runner = CliRunner()
    result = runner.invoke(
        cli_main,
        ["results", "--severity", "LOW", "--year", "2025", "--format", "md"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert "55666777-8" in result.output
    # Raw RUT for the CRITICAL provider must not appear here.
    assert "11222333-4" not in result.output


def test_results_help_renders() -> None:
    from audit_agents.cli import main as cli_main

    runner = CliRunner()
    result = runner.invoke(cli_main, ["results", "--help"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "--severity" in result.output
    assert "--year" in result.output
    assert "--format" in result.output
