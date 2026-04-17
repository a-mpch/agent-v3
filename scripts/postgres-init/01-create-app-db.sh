#!/bin/bash
# Docker-compose postgres init hook — runs ONCE on first boot of an
# empty chilecompra data volume (`/var/lib/postgresql/data`). Creates
# the `audit_agents_app` database alongside `chilecompra` so the app
# pool can connect without an explicit CREATE DATABASE step.
#
# IMPORTANT: this script does NOT run against an already-populated
# volume. Fresh `just smoke` invocations after `docker volume rm`
# get the DB for free. Otherwise operators must run
# `docker exec audit-agents-chilecompra psql -U postgres
#  -c 'CREATE DATABASE audit_agents_app'`
# manually (the runbook explains this).

set -e

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" <<-EOSQL
    CREATE DATABASE audit_agents_app;
EOSQL
