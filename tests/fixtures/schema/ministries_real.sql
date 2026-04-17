-- tests/fixtures/schema/ministries_real.sql
--
-- Real-schema DDL mirroring the live-probed (2026-04-20) shapes of
-- ``ministries.ubo_paths`` and ``ministries.provider_alerts``. Used by
-- connector tests for ``MinistriesRepo.ubo_paths_real`` and
-- ``provider_alerts_real``.
--
-- Column list + types are verbatim from the probe:
--
--   ministries.ubo_paths:
--     provider_rut   varchar(20) NOT NULL  (dashed or dash-free)
--     ubo_rut        varchar(20) NOT NULL
--     ubo_name       text
--     ubo_type       varchar(30) NOT NULL
--     path_ruts      jsonb NOT NULL
--     path_names     jsonb
--     path_depth     smallint NOT NULL  (0..20)
--     effective_pct  numeric(7,4)       (0..100)
--     resolved_at    timestamptz NOT NULL
--     UNIQUE (provider_rut, ubo_rut)
--
--   ministries.provider_alerts:
--     provider_rut       varchar(20) NOT NULL
--     provider_name      text NOT NULL
--     period_year        smallint NOT NULL
--     total_amount_clp   numeric(22,2)
--     total_orders       integer
--     linked_person_rut  varchar(20) NOT NULL
--     linked_person_name text
--     link_type          varchar(30) NOT NULL
--     ownership_depth    smallint
--     effective_pct      numeric(7,4)
--     employee_id        bigint NOT NULL
--
-- Seed RUTs are dash-free to match how the real upstream loader stores
-- them. Tests must pass in dashed / dash-free / dotted
-- input variants and still locate the rows. Every seeded RUT here has
-- been verified against the Chilean modulo-11 check digit so pydantic
-- validation via RealOwnershipPath / RealProviderAlert will not reject
-- a row.
--
-- Canonical -> dash-free cheat-sheet for the seeded IDs:
--   79690660-K   -> 79690660K     (Provider A)
--   76086428-5   -> 760864285     (Provider B)
--   96929960-7   -> 969299607     (Provider C - unused in alerts; reserved)
--   10000050-4   -> 100000504     (UBO: Juan Perez)
--   10000069-5   -> 100000695     (UBO: Maria Gonzalez)
--   10000085-7   -> 100000857     (UBO: Pedro Soto)
--   10000103-9   -> 100001039     (UBO: deep leaf person)
--   11111111-1   -> 111111111     (UBO: Otro Socio — Provider B)
--   20000000-5   -> 200000005     (intermediate holdco 1)
--   30000007-K   -> 30000007K     (intermediate holdco 2)
--   40000007-7   -> 400000077     (intermediate holdco 3)

CREATE TABLE ubo_paths (
    provider_rut   VARCHAR(20)  NOT NULL,
    ubo_rut        VARCHAR(20)  NOT NULL,
    ubo_name       TEXT,
    ubo_type       VARCHAR(30)  NOT NULL,
    path_ruts      JSONB        NOT NULL,
    path_names     JSONB,
    path_depth     SMALLINT     NOT NULL,
    effective_pct  NUMERIC(7,4),
    resolved_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (provider_rut, ubo_rut)
);
CREATE INDEX ix_ubo_paths_provider  ON ubo_paths (provider_rut);
CREATE INDEX ix_ubo_paths_ubo       ON ubo_paths (ubo_rut);
CREATE INDEX ix_ubo_paths_depth     ON ubo_paths (path_depth);
CREATE INDEX ix_ubo_paths_type      ON ubo_paths (ubo_type);

CREATE TABLE provider_alerts (
    provider_rut       VARCHAR(20)   NOT NULL,
    provider_name      TEXT          NOT NULL,
    period_year        SMALLINT      NOT NULL,
    total_amount_clp   NUMERIC(22,2),
    total_orders       INTEGER,
    linked_person_rut  VARCHAR(20)   NOT NULL,
    linked_person_name TEXT,
    link_type          VARCHAR(30)   NOT NULL,
    ownership_depth    SMALLINT,
    effective_pct      NUMERIC(7,4),
    employee_id        BIGINT        NOT NULL
);
CREATE INDEX ix_provider_alerts_provider ON provider_alerts (provider_rut);
CREATE INDEX ix_provider_alerts_year     ON provider_alerts (period_year);
CREATE INDEX ix_provider_alerts_link     ON provider_alerts (link_type);

-- ---------------------------------------------------------------------------
-- Seed data (ubo_paths).
--
-- Provider A (79690660K) has 4 rows at depths 1 / 3 / 5 / 7 so max_depth=5
-- filter is observable — the depth-7 row must be excluded when max_depth=5.
-- Provider B (760864285) has a single depth-2 row for cross-provider
-- isolation checks.
-- ---------------------------------------------------------------------------

INSERT INTO ubo_paths
  (provider_rut, ubo_rut, ubo_name, ubo_type, path_ruts, path_names, path_depth, effective_pct)
VALUES
  ('79690660K', '100000504', 'Juan Perez',       'person', '["79690660K","100000504"]'::jsonb,
    '["ACME SA","Juan Perez"]'::jsonb, 1, 100.0000),
  ('79690660K', '100000695', 'Maria Gonzalez',   'person', '["79690660K","200000005","100000695"]'::jsonb,
    '["ACME SA","Holdco","Maria Gonzalez"]'::jsonb, 3, 60.0000),
  ('79690660K', '100000857', 'Pedro Soto',       'person', '["79690660K","200000005","30000007K","100000857"]'::jsonb,
    '["ACME SA","Holdco","MidCo","Pedro Soto"]'::jsonb, 5, 25.0000),
  ('79690660K', '100001039', 'Far Away Person',  'person', '["79690660K","200000005","30000007K","400000077","100001039"]'::jsonb,
    NULL, 7, 5.0000),
  ('760864285', '111111111', 'Otro Socio',       'person', '["760864285","111111111"]'::jsonb,
    '["BETA SPA","Otro Socio"]'::jsonb, 2, 50.0000);

-- ---------------------------------------------------------------------------
-- Seed data (provider_alerts).
--
-- Provider A has rows spanning 2024 + 2025, mixed link_type values so
-- period_year + link_types filters are observable. Ordering test relies
-- on distinct effective_pct values (and one NULL) within a single
-- query result.
-- ---------------------------------------------------------------------------

INSERT INTO provider_alerts
  (provider_rut, provider_name, period_year, total_amount_clp, total_orders,
   linked_person_rut, linked_person_name, link_type, ownership_depth, effective_pct, employee_id)
VALUES
  -- Provider A — 2025 family (NULL effective_pct -> ordered last)
  ('79690660K', 'ACME SA',  2025, 1000000.00, 7, '100000504', 'Juan Perez',     'family',    NULL,    NULL, 101),
  -- Provider A — 2025 ownership depth=3 effective_pct=60
  ('79690660K', 'ACME SA',  2025, 1000000.00, 7, '100000695', 'Maria Gonzalez', 'ownership',    3, 60.0000, 102),
  -- Provider A — 2025 ownership depth=5 effective_pct=25
  ('79690660K', 'ACME SA',  2025, 1000000.00, 7, '100000857', 'Pedro Soto',     'ownership',    5, 25.0000, 103),
  -- Provider A — 2024 employee
  ('79690660K', 'ACME SA',  2024,  500000.00, 3, '100000504', 'Juan Perez',     'employee',  NULL,    NULL, 104),
  -- Provider B — 2025 family (cross-provider isolation)
  ('760864285', 'BETA SPA', 2025,  200000.00, 2, '111111111', 'Otro Socio',     'family',    NULL,    NULL, 201);
