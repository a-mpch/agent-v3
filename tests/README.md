# tests/ — audit-agents

## Connector test database provisioning

`tests/connectors/*` connect to the three Docker Postgres containers
(`just up`) via `pytest-postgresql`'s `postgresql_noproc` factory.
`postgresql_noproc` does NOT create the target database — it Janitors
one that already exists. Each container ships a production-name DB
(`chilecompra`, `ministries`, `dipres`). The connector tests use
sibling `*_test` DBs so nothing destructive touches production-shaped
data. Create these once per machine:

```sh
docker compose exec -T chilecompra psql -U postgres -c 'CREATE DATABASE chilecompra_test;'
docker compose exec -T ministries  psql -U postgres -c 'CREATE DATABASE ministries_test;'
docker compose exec -T dipres      psql -U postgres -c 'CREATE DATABASE dipres_test;'
```

This needs to be re-done any time the Docker volumes are wiped
(`docker compose down -v`). Re-creating is idempotent under the
`IF NOT EXISTS` pattern if you prefer — Postgres' `CREATE DATABASE`
doesn't support `IF NOT EXISTS`, so swallow the duplicate error or
check first.

The connectors themselves are a pure asyncpg + httpx layer; the tests
exercise them against the real Postgres containers (write-rejection probe
depends on the session-level `default_transaction_read_only=on` gate,
which is a genuine Postgres behaviour — not a mock).

## App test database provisioning

`tests/queue/*`, `tests/cache/*`, and `tests/pipeline/*` Janitor-manage
sibling databases on the `chilecompra` container (port 5435):

  - `audit_agents_test`       — pipeline_state + audit_results
  - `audit_agents_app_test`   — provider_jobs + llm_cache + harness_meters

Both are Janitor-managed per test (drop + create), but the parent
database must exist before the Janitor can attach. `CREATE DATABASE`
does not support `IF NOT EXISTS` — either swallow the duplicate error
or check first:

```sh
docker compose exec -T chilecompra psql -U postgres -c 'CREATE DATABASE audit_agents_test;'
docker compose exec -T chilecompra psql -U postgres -c 'CREATE DATABASE audit_agents_app_test;'
```

Role-separation tests assign fixture-only passwords in their isolated
databases; runtime role credentials are not stored in migrations.

## Tool-schema snapshots

`tests/__snapshots__/tool_schemas.json` pins the JSON schema of every
`@function_tool` in `src/audit_agents/tools/`. Any drift (rename,
default change, new parameter) fails `tests/tools/test_schemas.py`.

To accept an intentional change:

```sh
UPDATE_TOOL_SNAPSHOTS=1 uv run pytest tests/tools/test_schemas.py
```

The env-var path *rewrites* the snapshot and skips the assertion.
Re-run without the env var to verify the updated snapshot round-trips.
Review the updated snapshot alongside the tool-signature change so schema
drift is intentional.
