"""`audit-agents status` prints queue + daily-meter snapshot.

Expected output surface:

* One line per status bucket (`queued`, `running`, `done`, `failed`,
  `cost_exceeded`) with its count.
* The current day's `harness_meters.daily_usd_spent` value.

The test seeds a mix of statuses and checks the output via regex.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal

import asyncpg
import pytest
from click.testing import CliRunner


async def _seed_status_fixture(pool: asyncpg.Pool) -> None:
    run_id = uuid.uuid4()
    rows = [
        ("11111111-1", "queued"),
        ("22222222-2", "queued"),
        ("33333333-3", "running"),
        ("44444444-4", "done"),
        ("55555555-5", "done"),
        ("66666666-6", "failed"),
        ("77777777-7", "cost_exceeded"),
    ]
    async with pool.acquire() as conn:
        for rut, status in rows:
            await conn.execute(
                "INSERT INTO provider_jobs "
                "(audit_run_id, supplier_rut, fiscal_year, status) "
                "VALUES ($1, $2, $3, $4)",
                run_id,
                rut,
                2025,
                status,
            )
        await conn.execute(
            "INSERT INTO harness_meters (metric_name, metric_date, value) "
            "VALUES ('daily_usd_spent', current_date, $1) "
            "ON CONFLICT (metric_name, metric_date) DO UPDATE SET value = EXCLUDED.value",
            Decimal("4.25"),
        )


@pytest.mark.usefixtures("override_cli_dsns")
async def test_status_prints_counts_and_meter(app_pool: asyncpg.Pool) -> None:
    from audit_agents.cli import main as cli_main

    await _seed_status_fixture(app_pool)

    runner = CliRunner()
    result = runner.invoke(cli_main, ["status"], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    out = result.output

    # Every status label must appear with its count.
    assert re.search(r"queued\s*[:=]\s*2", out), out
    assert re.search(r"running\s*[:=]\s*1", out), out
    assert re.search(r"done\s*[:=]\s*2", out), out
    assert re.search(r"failed\s*[:=]\s*1", out), out
    assert re.search(r"cost_exceeded\s*[:=]\s*1", out), out
    # Daily meter surfaced.
    assert re.search(r"daily_usd_spent[^\n]*4\.25", out), out


@pytest.mark.usefixtures("override_cli_dsns")
async def test_status_handles_empty_queue(app_pool: asyncpg.Pool) -> None:
    from audit_agents.cli import main as cli_main

    del app_pool  # DB exists but is empty; runner goes via env DSN.

    runner = CliRunner()
    result = runner.invoke(cli_main, ["status"], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    # Empty queue → all counts are 0, meter 0.
    assert re.search(r"queued\s*[:=]\s*0", result.output), result.output
    assert re.search(r"done\s*[:=]\s*0", result.output), result.output
