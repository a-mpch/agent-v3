# audit-agents

Multi-agent harness that audits Chilean government providers (Chilecompra
suppliers) and produces per-provider risk profiles for manual auditor
review. The MVP runs a five-stage pipeline over each supplier:

```
order_analyzer → ubo_researcher → dipres_xref → council (3 personas × 2 rounds) → summarizer
```

See `docs/SPEC.md` for the architecture and operating contract.

## Prerequisites

- Docker (for the three Postgres containers)
- `uv` (Python 3.12 toolchain — see `.python-version`)
- `just` (recipe runner for verify / up / down — `brew install just`)

## Quickstart

```sh
# 1. Clone + install.
uv sync

# 2. Start the three local Postgres containers (chilecompra / ministries / dipres).
just up

# 3. One-time: provision the test databases (Janitor-managed per test,
#    but the parent DB must exist before the first Janitor run).
docker compose exec -T chilecompra psql -U postgres -c 'CREATE DATABASE chilecompra_test;'
docker compose exec -T ministries  psql -U postgres -c 'CREATE DATABASE ministries_test;'
docker compose exec -T dipres      psql -U postgres -c 'CREATE DATABASE dipres_test;'
docker compose exec -T chilecompra psql -U postgres -c 'CREATE DATABASE audit_agents_test;'
docker compose exec -T chilecompra psql -U postgres -c 'CREATE DATABASE audit_agents_app_test;'

# 4. Configure secrets.
cp .env.example .env
# Fill XAI_API_KEY and DEQUIENES_API_KEY before any paid run.

# 5. Green the gate.
just verify
```

## Seeding fixtures

`scripts/seed_fixtures.sh` provisions a fixture Chilecompra database so
you can exercise the CLI without live data:

```sh
./scripts/seed_fixtures.sh
```

The script creates `purchase_orders` rows for 10 synthetic suppliers in
fiscal year 2025 against the chilecompra container. RUTs follow the
`11.111.111-1` family so no real provider data touches the repo.

## Operator commands

```sh
# Enqueue top-N suppliers for a fiscal year.
uv run audit-agents enqueue --year 2025 --top 10

# Run the supervisor (Ctrl-C to stop; honours SIGTERM).
uv run audit-agents start --workers 4

# Snapshot queue depth + today's dollar meter.
uv run audit-agents status

# Replay a single job under a fresh audit_run_id (H3 idempotency).
uv run audit-agents replay --job-id 42

# Auditor read API — raw RUTs, evidence locators resolved inline.
uv run audit-agents results --severity CRITICAL --year 2025 --format md
```

All subcommands respond to `--help`. `audit-agents --version` reports
the installed version.

## Development workflow

`just verify` runs the local quality gate:
`ruff check` + `ruff format --check` + `mypy --strict src/` + `pytest`.

## Architecture

Full architecture lives in `docs/SPEC.md`. ADR decisions live in
`docs/adr/`.
