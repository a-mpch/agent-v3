-- tests/fixtures/schema/ministries.sql
--
-- Minimal ministries_db DDL. Column names derived from
-- queried tables (ubo_paths, v_all_family_conflicts with family_rut /
-- provider_rut / path_description / hops columns).
-- The upstream schema is owned by populate-family.py;
-- here we only need the shapes the Repo queries against.

CREATE TABLE ubo_paths (
    supplier_rut     TEXT NOT NULL,
    owner_rut        TEXT NOT NULL,
    owner_name       TEXT,
    role             TEXT NOT NULL,
    ownership_pct    NUMERIC(5,2),
    hops             INT  NOT NULL,
    path_description TEXT NOT NULL,
    PRIMARY KEY (supplier_rut, owner_rut, role)
);

CREATE TABLE family_conflicts (
    family_rut        TEXT NOT NULL,
    provider_rut      TEXT NOT NULL,
    employee_rut      TEXT NOT NULL,
    employee_name     TEXT,
    employee_org      TEXT,
    relationship      TEXT NOT NULL,
    path_description  TEXT NOT NULL,
    PRIMARY KEY (family_rut, provider_rut, employee_rut, relationship)
);

CREATE VIEW v_all_family_conflicts AS
    SELECT family_rut, provider_rut, employee_rut, employee_name,
           employee_org, relationship, path_description
      FROM family_conflicts;

-- Synthetic UBO paths for the 3 suppliers.
INSERT INTO ubo_paths (supplier_rut, owner_rut, owner_name, role, ownership_pct, hops, path_description) VALUES
    ('11111111-1', '44444444-4', 'Juan Perez',          'beneficial_owner', 100.00, 1, '11111111-1 -> 44444444-4'),
    ('22222222-2', '55555555-5', 'Maria Gonzalez',      'beneficial_owner',  60.00, 1, '22222222-2 -> 55555555-5'),
    ('22222222-2', '66666666-6', 'Inversora Holding SpA','shareholder',      40.00, 1, '22222222-2 -> 66666666-6'),
    ('33333333-3', '77777777-7', 'Pedro Soto',          'director',           0.00, 1, '33333333-3 -> 77777777-7 (director)');

INSERT INTO family_conflicts (family_rut, provider_rut, employee_rut, employee_name, employee_org, relationship, path_description) VALUES
    ('44444444-4', '11111111-1', '88888888-8', 'Ana Perez',   'Ministerio A', 'sibling', 'Juan Perez (44-) sibling Ana Perez (88-)'),
    ('55555555-5', '22222222-2', '99999999-9', 'Carlos Gonzalez', 'Ministerio A', 'spouse', 'Maria Gonzalez (55-) spouse Carlos Gonzalez (99-)');
