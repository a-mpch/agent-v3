"""Queue test fixtures.

The shared `app_dsn` fixture lives in the top-level `tests/conftest.py`
so a single pytest-postgresql Janitor manages the
`audit_agents_app_test` DB (same template → colliding Janitors
otherwise raise `psycopg.errors.DuplicateDatabase`).

Full role separation uses `audit_migrator`, `audit_app`, and
`audit_reader`; these tests use the `postgres` superuser.
"""
