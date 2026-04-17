# Justfile — audit-agents developer commands.

set shell := ["bash", "-euo", "pipefail", "-c"]
set dotenv-load := true

default:
    @just --list

# Bring up the local Postgres trio (chilecompra / ministries / dipres).
up:
    docker compose up -d chilecompra ministries dipres
    docker compose ps

# Tear down the local Postgres trio (volumes preserved).
down:
    docker compose down

# Local verification gate.
verify:
    uv run ruff check .
    uv run ruff format --check .
    uv run mypy --strict src/
    uv run pytest -q

# Run the real-data integration suite against externally supplied DSNs.
# Requires AUDIT_AGENTS_REAL_TEST=1, CHILECOMPRA_DSN, MINISTRIES_DSN, and
# DIPRES_DSN to be set in the shell or in a dotenv file.
test-real:
    AUDIT_AGENTS_REAL_TEST=1 uv run pytest -m real_data -q

# Open a psql shell in one of the three Postgres containers.
# Usage: `just shell-pg chilecompra` | `just shell-pg ministries` | `just shell-pg dipres`.
shell-pg service:
    docker compose exec {{service}} psql -U postgres -d {{service}}

# -------- Deploy story (Docker Compose smoke) --------

# Build the audit-agents application image.
build:
    docker compose build audit-agents

# Apply every migration + upstream fixture DDL inside the container.
migrate:
    docker compose run --rm audit-agents migrate --target all

# Insert N synthetic providers across the three upstream DBs.
seed PROVIDERS="10":
    docker compose run --rm audit-agents seed-fixtures --providers {{PROVIDERS}}

# Full smoke: up -> build -> migrate -> seed -> enqueue -> drain -> report.
# Relies on DEQUIENES_MOCK=1 in compose so no real UBO key is needed;
# xAI calls are real (see .env:XAI_API_KEY). Halts the drain at 10 minutes
# via timeout(1) to keep CI bounded.
smoke PROVIDERS="2":
    docker compose up -d chilecompra ministries dipres
    sleep 5
    docker compose run --rm audit-agents migrate --target all
    docker compose run --rm audit-agents seed-fixtures --providers {{PROVIDERS}}
    @echo "=== Enqueuing {{PROVIDERS}} providers for 2025 ==="
    docker compose run --rm audit-agents enqueue --year 2025 --top {{PROVIDERS}}
    @echo "=== Draining (max 10 min) ==="
    timeout 600 docker compose run --rm audit-agents start --workers 2 --drain-and-exit || echo "drain completed or timed out"
    @echo "=== Results ==="
    docker compose run --rm audit-agents results --severity CRITICAL --year 2025 --format md || true
    docker compose run --rm audit-agents results --severity HIGH --year 2025 --format md || true
    docker compose run --rm audit-agents status
