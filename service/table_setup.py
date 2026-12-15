"""
Creates all DEMO DATA platform store tables on startup (IF NOT EXISTS).
Safe to run every time the server starts -- idempotent.
Called from main.py on_startup after the PG pool is initialised.
"""

import logging
from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

CREATE_TABLES = """
-- Profiles (with feature overrides stored as JSONB)
CREATE TABLE IF NOT EXISTS ddpa_profiles (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    description   TEXT,
    status        TEXT NOT NULL DEFAULT 'draft',
    selections    JSONB NOT NULL DEFAULT '{}',
    overrides     JSONB NOT NULL DEFAULT '{}',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Per-profile database bookkeeping (see service/profile_db.py). Idempotent for databases created before this existed.
ALTER TABLE ddpa_profiles ADD COLUMN IF NOT EXISTS db_name         TEXT;
ALTER TABLE ddpa_profiles ADD COLUMN IF NOT EXISTS db_status       TEXT NOT NULL DEFAULT 'none';
ALTER TABLE ddpa_profiles ADD COLUMN IF NOT EXISTS db_error        TEXT;
ALTER TABLE ddpa_profiles ADD COLUMN IF NOT EXISTS db_created_at   TIMESTAMPTZ;
ALTER TABLE ddpa_profiles ADD COLUMN IF NOT EXISTS current_version INT;
-- A profile owns one manually provisioned ERP database. Never stores credentials.
ALTER TABLE ddpa_profiles ADD COLUMN IF NOT EXISTS apm_binding JSONB;
CREATE UNIQUE INDEX IF NOT EXISTS ux_ddpa_profile_apm_database ON ddpa_profiles
    ((apm_binding->>'api_host'), (apm_binding->>'database')) WHERE apm_binding IS NOT NULL;

-- Applicability rules
CREATE TABLE IF NOT EXISTS ddpa_rules (
    id            TEXT PRIMARY KEY,
    feature_id    TEXT NOT NULL,
    dimension_id  TEXT NOT NULL,
    value_id      TEXT NOT NULL,
    applicability TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Custom dimensions added by people (the built-in ones stay in the frontend seed)
CREATE TABLE IF NOT EXISTS ddpa_dimensions (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    description   TEXT NOT NULL DEFAULT '',
    precedence    DOUBLE PRECISION NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Priority order of ALL dimensions (built-in and custom). Higher number = wins when dimensions disagree.
CREATE TABLE IF NOT EXISTS ddpa_dimension_order (
    id            TEXT PRIMARY KEY,
    precedence    DOUBLE PRECISION NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Dimension values (dimension structure stays in seed; values are user-managed)
CREATE TABLE IF NOT EXISTS ddpa_dimension_values (
    id            TEXT PRIMARY KEY,
    dimension_id  TEXT NOT NULL,
    name          TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(dimension_id, name)
);

-- ── Change history (audit log) ───────────────────────────────────────────────
-- One row per change to a profile, dimension, rule or generation. Written by the backend in the
-- same transaction as the change itself (see service/audit_service.py). There is no login yet, so actor stays NULL.
CREATE TABLE IF NOT EXISTS ddpa_audit_log (
    id            BIGSERIAL PRIMARY KEY,
    at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor         TEXT,
    entity_type   TEXT NOT NULL,
    entity_id     TEXT,
    entity_name   TEXT,
    action        TEXT NOT NULL,
    summary       TEXT NOT NULL DEFAULT '',
    profile_id    TEXT,
    before        JSONB,
    after         JSONB,
    meta          JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_ddpa_audit_at           ON ddpa_audit_log (at DESC);
CREATE INDEX IF NOT EXISTS ix_ddpa_audit_profile_at   ON ddpa_audit_log (profile_id, at DESC);
CREATE INDEX IF NOT EXISTS ix_ddpa_audit_entity_at    ON ddpa_audit_log (entity_type, at DESC);

-- ── Generation events, mirrored from each profile database ───────────────────
-- One row per Generate click. The rows themselves stay in the profile's own database; this copy is what lets the
-- Dashboard answer "how many runs / rows" with one cheap query instead of opening every profile database.
-- (profile_id, run_id) is unique, so mirroring the same event twice just updates it.
CREATE TABLE IF NOT EXISTS ddpa_generation_log (
    id                   BIGSERIAL PRIMARY KEY,
    profile_id           TEXT NOT NULL,
    profile_name         TEXT,
    run_id               BIGINT NOT NULL,
    seq_no               INT,
    mode                 TEXT,
    status               TEXT NOT NULL DEFAULT 'completed',
    screens_total        INT NOT NULL DEFAULT 0,
    screens_ok           INT NOT NULL DEFAULT 0,
    screens_failed       INT NOT NULL DEFAULT 0,
    screens_new_version  INT NOT NULL DEFAULT 0,
    screens_appended     INT NOT NULL DEFAULT 0,
    screens_reused       INT NOT NULL DEFAULT 0,
    rows_added           INT NOT NULL DEFAULT 0,
    duration_seconds     DOUBLE PRECISION,
    domain               TEXT,
    geography            TEXT,
    started_at           TIMESTAMPTZ,
    finished_at          TIMESTAMPTZ,
    summary              JSONB NOT NULL DEFAULT '[]',
    UNIQUE (profile_id, run_id)
);
CREATE INDEX IF NOT EXISTS ix_ddpa_genlog_finished ON ddpa_generation_log (finished_at DESC);
CREATE INDEX IF NOT EXISTS ix_ddpa_genlog_profile  ON ddpa_generation_log (profile_id, seq_no DESC);

-- ── One summary row per profile (the Dashboard reads this) ───────────────────
-- total_rows = rows in the profile's CURRENT data (the current version of every screen);
-- rows_all_versions also counts the older versions that are kept.
CREATE TABLE IF NOT EXISTS ddpa_profile_stats (
    profile_id             TEXT PRIMARY KEY,
    screens_with_data      INT NOT NULL DEFAULT 0,
    total_rows             INT NOT NULL DEFAULT 0,
    rows_all_versions      INT NOT NULL DEFAULT 0,
    total_screen_versions  INT NOT NULL DEFAULT 0,
    generation_events      INT NOT NULL DEFAULT 0,
    last_generated_at      TIMESTAMPTZ,
    last_status            TEXT,
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ── Unique-key history ───────────────────────────────────────────────────────
-- Every identifier / unique-key value (DomainCode, SkillCode ...) the app has generated, pushed to APM, or learned is
-- already taken in APM. The generator reads this before generating so it never hands out a value twice, whichever
-- profile or version asks. source: generated | pushed | apm_duplicate (APM itself said the value exists).
-- value_norm (trimmed, lower case) is what is compared, because the APM database ignores case.
CREATE TABLE IF NOT EXISTS ddpa_used_keys (
    id          BIGSERIAL PRIMARY KEY,
    screen_key  TEXT NOT NULL,
    field_name  TEXT NOT NULL,
    value       TEXT NOT NULL,
    value_norm  TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'generated',
    profile_id  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (screen_key, field_name, value_norm, source)
);
CREATE INDEX IF NOT EXISTS ix_ddpa_used_keys_lookup ON ddpa_used_keys (screen_key, field_name);

-- ── APM screen -> module/endpoint memory ────────────────────────────────────
-- Where a screen's Save endpoint was really found (it is not always in the module the KMS names, e.g. Role lives in
-- Framework). Searched once, then reused by everyone; re-verified on use and re-searched if the endpoint moves.
CREATE TABLE IF NOT EXISTS ddpa_apm_screen_map (
    kms_module_norm  TEXT NOT NULL,
    screen_norm      TEXT NOT NULL,
    kms_module       TEXT,
    screen           TEXT,
    apm_module       TEXT NOT NULL,
    path_prefix      TEXT NOT NULL,
    entity           TEXT NOT NULL,
    endpoint_path    TEXT NOT NULL,
    schema_name      TEXT NOT NULL,
    confidence       REAL,
    matched_by       TEXT NOT NULL DEFAULT 'kms_module',
    resolved_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (kms_module_norm, screen_norm)
);

-- ── Learned field size limits ───────────────────────────────────────────────
-- APM's swagger often leaves out how long a text field may be while the real database column is small. When APM rejects
-- a value as "truncated", the width of the column is read from its answer and kept here (see service/column_limits.py),
-- so that field is fitted correctly for every user from then on. The smallest width ever seen is kept.
CREATE TABLE IF NOT EXISTS ddpa_column_limits (
    schema_norm   TEXT NOT NULL,
    field_norm    TEXT NOT NULL,
    schema_name   TEXT,
    field_name    TEXT,
    max_length    INT  NOT NULL,
    learned_from  TEXT NOT NULL DEFAULT 'apm_error',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (schema_norm, field_norm)
);

-- ── Learned unique fields ───────────────────────────────────────────────────
-- Unique keys are not only codes: UOM also has UNIQUE KEY UKMUOM_UOMNAME. When APM rejects a push as a duplicate, the
-- field that held the colliding value is remembered here (see service/unique_fields.py), so every later generation
-- treats it as a unique key: its values are remembered, kept out of the prompt, and de-duplicated.
CREATE TABLE IF NOT EXISTS ddpa_unique_fields (
    schema_norm      TEXT NOT NULL,
    field_norm       TEXT NOT NULL,
    schema_name      TEXT,
    field_name       TEXT,
    constraint_name  TEXT,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (schema_norm, field_norm)
);

-- ── Learned real JSON types ─────────────────────────────────────────────────
-- Swagger says a field is a number; APM's real DTO sometimes wants text (or the reverse). APM's own error says so
-- ("Cannot get the value of a token type 'Number' as a string"); the real type is kept here (see
-- service/field_types.py) and applied before the next push, for every user.
CREATE TABLE IF NOT EXISTS ddpa_field_types (
    schema_norm   TEXT NOT NULL,
    field_norm    TEXT NOT NULL,
    schema_name   TEXT,
    field_name    TEXT,
    json_type     TEXT NOT NULL,
    learned_from  TEXT NOT NULL DEFAULT 'apm_error',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (schema_norm, field_norm)
);

-- ── Learned values for fields the generated row does not carry ──────────────
-- When the database needs a value the row has none for (a CHECK constraint on SourceType, a NOT NULL column), the
-- value APM accepted after probing is kept here (see service/learned_values.py). Always reported as unverified.
CREATE TABLE IF NOT EXISTS ddpa_learned_values (
    schema_norm   TEXT NOT NULL,
    field_norm    TEXT NOT NULL,
    schema_name   TEXT,
    field_name    TEXT,
    value         JSONB,
    reason        TEXT,
    learned_from  TEXT NOT NULL DEFAULT 'probe',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (schema_norm, field_norm)
);

-- ── APM targets ─────────────────────────────────────────────────────────────
-- The APM databases rows can be pushed to (service/apm_targets.py). Holds where to log in and as whom; NEVER a password
-- (the password is typed at push time). header_overrides = optional {Login-header field: value} for values that differ per server.
CREATE TABLE IF NOT EXISTS ddpa_apm_targets (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    server           TEXT NOT NULL DEFAULT 'qcws',
    login_url        TEXT NOT NULL,
    api_host         TEXT NOT NULL,
    database_name    TEXT NOT NULL,
    user_code        TEXT NOT NULL,
    header_overrides JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One note so the history does not look empty; changes made before this existed were not recorded and are not invented.
INSERT INTO ddpa_audit_log (entity_type, entity_id, entity_name, action, summary)
SELECT 'system', 'history', 'Change history', 'created',
       'Change history started. Changes made before this point were not recorded.'
WHERE NOT EXISTS (SELECT 1 FROM ddpa_audit_log WHERE entity_type = 'system' AND entity_id = 'history');
"""

# `CREATE TABLE IF NOT EXISTS` does not add a column to target tables created by the previous URL-based version.
APM_TARGET_SERVER_MIGRATION = """
ALTER TABLE ddpa_apm_targets ADD COLUMN IF NOT EXISTS server TEXT;
UPDATE ddpa_apm_targets
   SET server = CASE
       WHEN lower(api_host) LIKE '%api-qcls.%' THEN 'qcls'
       WHEN lower(api_host) LIKE '%api-dev.%' THEN 'dev'
       ELSE 'qcws'
   END
 WHERE server IS NULL OR server = '';
ALTER TABLE ddpa_apm_targets ALTER COLUMN server SET DEFAULT 'qcws';
ALTER TABLE ddpa_apm_targets ALTER COLUMN server SET NOT NULL;
"""


async def run_migrations() -> None:
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(CREATE_TABLES)
        await conn.execute(APM_TARGET_SERVER_MIGRATION)
    logger.info("DB migrations complete -- all DEMO DATA platform tables ready.")
