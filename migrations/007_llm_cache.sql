-- migrations/007_llm_cache.sql
--
-- SPEC §3.4 — Postgres-backed LLM response cache. Required (not optional)
-- for the MVP cost targets.
--
-- Key shape:
--     sha256(model_id + ":" + prompt_version + ":" + sha256(input_canonical))
--
-- Canonicalisation of `input_canonical` is
-- `json.dumps(inputs, sort_keys=True, separators=(",", ":"))` — same rule
-- we use for `provider_jobs.payload` so an input reconstructed from the
-- job payload reproduces the cache key deterministically.
--
-- Invalidation: because the key includes `prompt_version`, bumping
-- `prompts/council_contrarian.v3.txt` -> `v4.txt` invalidates only the
-- contrarian role's cached rows (SPEC §3.4 / Phase 7 DoD).

-- up:
CREATE TABLE IF NOT EXISTS llm_cache (
    key             TEXT PRIMARY KEY,
    model_id        TEXT         NOT NULL,
    role            TEXT         NOT NULL,
    prompt_version  TEXT         NOT NULL,
    input_hash      TEXT         NOT NULL,
    output_json     JSONB        NOT NULL,
    usage_json      JSONB,
    dollars         NUMERIC(10,4),
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Nightly TTL sweep (SPEC §3.4 — 30-day window) is served by created_at.
CREATE INDEX IF NOT EXISTS ix_llm_cache_created_at
    ON llm_cache (created_at);

-- Fast prompt-bump invalidation lookup: DELETE FROM llm_cache
--   WHERE role = $1 AND prompt_version = $2;
CREATE INDEX IF NOT EXISTS ix_llm_cache_role_version
    ON llm_cache (role, prompt_version);

-- down:
DROP INDEX IF EXISTS ix_llm_cache_role_version;
DROP INDEX IF EXISTS ix_llm_cache_created_at;
DROP TABLE IF EXISTS llm_cache;
