"""Postgres `SKIP LOCKED` job queue + leases.

Package name `queue` shadows the stdlib `queue` module intentionally;
every internal caller uses the fully-qualified `audit_agents.queue`
path so no ambiguity arises.
"""
