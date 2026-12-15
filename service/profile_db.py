"""
One Postgres database per demo profile.

  - The platform DB (PG_DB, e.g. "demo-data") stays the control plane: ddpa_profiles records, for each
    profile, its db_name / db_status / db_error / current_version.
  - Each profile gets its OWN database on the same server with the same credentials, named
    ddp_<profile-name> (e.g. "Acme Retail" -> ddp_acme_retail; no numbers or hashes are added). It is created automatically when the profile is first saved and dropped
    when the profile is deleted.
  - Inside a profile database there are 6 fixed tables (see PROFILE_DB_DDL; dd_entities holds the connected universe). Generated rows are stored
    as JSONB, so a new screen or a changed field list never needs a table change.

      dd_runs            one row per Generate click (a "generation event")
      dd_screen_versions one row per screen version: each screen has its own v1, v2, v3 ... and one current version
      dd_run_screens     what an event did to a screen (new version / appended rows / failed / reused)
      dd_rows            the rows; screen_version_id says which screen version they belong to, run_id which event added them

Safe to call repeatedly: creation, migration and drop are all idempotent. Schema version 2 (per-screen versions)
is applied to older databases automatically, the first time they are opened (see _migrate).
"""

import asyncio
import logging
import re
from collections import OrderedDict

import asyncpg

from service.postgres_client import connection_kwargs, get_pool, _init_connection

logger = logging.getLogger(__name__)

NAME_PREFIX = "ddp_"
# CREATE/DROP DATABASE cannot take parameters, so the identifier is validated hard before it is quoted.
_NAME_RE = re.compile(r"^ddp_[a-z0-9_]{1,58}$")
SCHEMA_VERSION = 2

# Serialises schema migration across workers (the save path uses its own key, see run_store.py).
_MIGRATION_LOCK_KEY = 7_411_002

# Open at most this many profile pools at once; the least recently used one is closed.
MAX_OPEN_POOLS = 6
POOL_MAX_SIZE = 2

PROFILE_DB_DDL = """
CREATE TABLE IF NOT EXISTS dd_schema_version (
    version     INT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One row per Generate click (a "generation event"). Since schema v2 it is no longer the container of the data:
-- the data lives in dd_screen_versions. version_no is kept for older databases and always equals seq_no for new
-- events; is_current is no longer used.
CREATE TABLE IF NOT EXISTS dd_runs (
    id                  BIGSERIAL PRIMARY KEY,
    version_no          INT NOT NULL UNIQUE,
    status              TEXT NOT NULL DEFAULT 'completed',
    is_current          BOOLEAN NOT NULL DEFAULT FALSE,
    top_up              BOOLEAN NOT NULL DEFAULT FALSE,
    domain              TEXT,
    subdomain           TEXT,
    geography           TEXT,
    resolved_geography  TEXT,
    mode                TEXT,
    seed                TEXT,
    row_count_requested INT,
    note                TEXT,
    params              JSONB NOT NULL DEFAULT '{}',
    started_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at         TIMESTAMPTZ
);
ALTER TABLE dd_runs ADD COLUMN IF NOT EXISTS seq_no INT;      -- per-profile counter of events, shown as "#12"
CREATE UNIQUE INDEX IF NOT EXISTS ux_dd_runs_seq_no ON dd_runs (seq_no);

-- One row per version of one screen (v1, v2, ...). Exactly one version per screen is current.
-- screen_key identifies the screen: its KMS screen id (upper case), or its name when it has no id.
CREATE TABLE IF NOT EXISTS dd_screen_versions (
    id              BIGSERIAL PRIMARY KEY,
    screen_key      TEXT NOT NULL,
    screen          TEXT NOT NULL,
    screen_id       TEXT,
    feature_id      TEXT,
    feature_name    TEXT,
    module          TEXT,
    kms_module      TEXT,
    data_template   TEXT,
    resolved_via    TEXT,
    fields_source   TEXT,
    fields          JSONB NOT NULL DEFAULT '[]',
    apm_ready       BOOLEAN NOT NULL DEFAULT FALSE,
    version_no      INT NOT NULL,
    is_current      BOOLEAN NOT NULL DEFAULT FALSE,
    row_count       INT NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'ok',
    created_run_id  BIGINT REFERENCES dd_runs(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (screen_key, version_no)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_dd_screen_versions_current ON dd_screen_versions (screen_key) WHERE is_current;
CREATE INDEX IF NOT EXISTS ix_dd_screen_versions_screen ON dd_screen_versions (screen_key, is_current);

-- What a generation event did to a screen. Before schema v2 this was "the screens inside a version".
CREATE TABLE IF NOT EXISTS dd_run_screens (
    id             BIGSERIAL PRIMARY KEY,
    run_id         BIGINT NOT NULL REFERENCES dd_runs(id) ON DELETE CASCADE,
    feature_id     TEXT,
    feature_name   TEXT,
    data_template  TEXT,
    screen         TEXT NOT NULL,
    screen_id      TEXT,
    module         TEXT,
    kms_module     TEXT,
    resolved_via   TEXT,
    fields_source  TEXT,
    fields         JSONB NOT NULL DEFAULT '[]',
    status         TEXT NOT NULL,
    message        TEXT,
    apm_ready      BOOLEAN NOT NULL DEFAULT FALSE,
    row_count      INT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_dd_run_screens_run ON dd_run_screens(run_id);
ALTER TABLE dd_run_screens ADD COLUMN IF NOT EXISTS screen_version_id BIGINT REFERENCES dd_screen_versions(id) ON DELETE SET NULL;
ALTER TABLE dd_run_screens ADD COLUMN IF NOT EXISTS action            TEXT;   -- new_version | appended | failed | reused
ALTER TABLE dd_run_screens ADD COLUMN IF NOT EXISTS rows_added        INT NOT NULL DEFAULT 0;
ALTER TABLE dd_run_screens ADD COLUMN IF NOT EXISTS reused_row_ids    JSONB;
CREATE INDEX IF NOT EXISTS ix_dd_run_screens_version ON dd_run_screens (screen_version_id);

-- Every generated row, tagged with its screen version; the values are one JSONB block.
-- run_id is the generation event that ADDED the row (that is what marks "new in the last add").
CREATE TABLE IF NOT EXISTS dd_rows (
    id             BIGSERIAL PRIMARY KEY,
    run_screen_id  BIGINT NOT NULL REFERENCES dd_run_screens(id) ON DELETE CASCADE,
    run_id         BIGINT NOT NULL REFERENCES dd_runs(id) ON DELETE CASCADE,
    screen         TEXT NOT NULL,
    row_index      INT NOT NULL,
    data           JSONB NOT NULL,
    edited         BOOLEAN NOT NULL DEFAULT FALSE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_dd_rows_screen ON dd_rows(screen, run_id);
CREATE INDEX IF NOT EXISTS ix_dd_rows_data ON dd_rows USING GIN (data);
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS screen_version_id BIGINT REFERENCES dd_screen_versions(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS ix_dd_rows_version ON dd_rows (screen_version_id, row_index);

-- Push to APM, remembered per row (so it is still there whenever the data is opened again).
-- push_status: NULL = never pushed | 'saved' = APM accepted it | 'failed' = the last try was rejected (push_message says why).
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS push_status  TEXT;
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS push_message TEXT;
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS pushed_at    TIMESTAMPTZ;
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS push_target  TEXT;      -- the APM database the row went to
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS push_context JSONB;     -- target identity only; no credentials/responses
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS replay_manifest JSONB;  -- portable row key and parent references; no ERP IDs
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS erp_id JSONB;           -- confirmed ID, scoped by push_context
ALTER TABLE dd_rows ADD COLUMN IF NOT EXISTS source       TEXT;      -- NULL = generated | 'edited' = changed by hand | 'manual' = added by hand
CREATE INDEX IF NOT EXISTS ix_dd_rows_push ON dd_rows (screen_version_id, push_status);

-- The connected universe of the profile (service/entity_registry.py): the named entities (employees, customers, branches ...)
-- that every screen of the demo draws from, so one name is one entity everywhere. basis = the profile settings it was written for.
CREATE TABLE IF NOT EXISTS dd_entities (
    id           BIGSERIAL PRIMARY KEY,
    entity_type  TEXT NOT NULL,
    seq          INT  NOT NULL,
    entity_key   TEXT NOT NULL,
    name         TEXT NOT NULL,
    attrs        JSONB NOT NULL DEFAULT '{}',
    basis        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (entity_type, entity_key)
);
CREATE INDEX IF NOT EXISTS ix_dd_entities_type ON dd_entities (entity_type, seq);

INSERT INTO dd_schema_version (version) VALUES (1) ON CONFLICT DO NOTHING;
"""


def screen_key(screen_id: str | None, screen_name: str | None) -> str:
    """The identity of a screen inside a profile database: its KMS screen id, else its name; always upper case.
    (Display names are not unique across modules, which is why the id comes first.)"""
    return (str(screen_id or "").strip() or str(screen_name or "").strip()).upper() or "UNKNOWN"


# ── naming ────────────────────────────────────────────────────────────────────

def slugify_name(text: str | None, limit: int = 40) -> str:
    """Lower case letters and digits only, everything else becomes one underscore: 'Acme Retail!' -> 'acme_retail'."""
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:limit].strip("_") or "profile"


def db_name_for(profile_id: str) -> str:
    """Last-resort name, only used when a profile has no db_name stored yet: ddp_<profile-id-slug>, no hash.
    The real name is chosen from the profile NAME when the database is first created (see _claim_db_name)."""
    return f"{NAME_PREFIX}{slugify_name(profile_id)}"


# Serialises the choice of a database name, so two profiles created at the same moment cannot pick the same one.
_NAME_LOCK_KEY = 7_411_003


async def _claim_db_name(profile_id: str) -> str:
    """The database name of this profile. Kept as it is when one is already stored (so existing databases, and
    renamed profiles, keep working). Otherwise ddp_<profile name>; only if that name is already taken by another
    profile or an existing database is _2, _3 ... added, so two profiles never share one database.
    The chosen name is stored on the profile before anything is created."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _NAME_LOCK_KEY)
            row = await conn.fetchrow("SELECT name, db_name FROM ddpa_profiles WHERE id = $1", profile_id)
            if row is None:
                raise LookupError(f"Profile {profile_id!r} not found")
            if row["db_name"]:
                return row["db_name"]
            base = f"{NAME_PREFIX}{slugify_name(row['name'])}"
            taken = {r["db_name"] for r in await conn.fetch(
                "SELECT db_name FROM ddpa_profiles WHERE db_name IS NOT NULL AND id <> $1", profile_id)}
            taken |= {r["datname"] for r in await conn.fetch("SELECT datname FROM pg_database WHERE datname LIKE 'ddp\\_%'")}
            candidate, n = base, 1
            while candidate in taken:
                n += 1
                candidate = f"{base}_{n}"
            await conn.execute("UPDATE ddpa_profiles SET db_name = $2 WHERE id = $1", profile_id, candidate)
            return candidate


def _checked(name: str) -> str:
    if not _NAME_RE.match(name or ""):
        raise ValueError(f"Refusing unsafe profile database name: {name!r}")
    return name


def _quote(name: str) -> str:
    return '"' + _checked(name) + '"'


# ── create / migrate / drop ───────────────────────────────────────────────────

_locks: dict[str, asyncio.Lock] = {}


def _lock_for(name: str) -> asyncio.Lock:
    return _locks.setdefault(name, asyncio.Lock())


async def _admin_connection() -> asyncpg.Connection:
    """CREATE/DROP DATABASE must run outside a transaction; a plain connection to the platform DB does."""
    return await asyncpg.connect(**connection_kwargs(), timeout=15)


async def database_exists(name: str) -> bool:
    conn = await _admin_connection()
    try:
        return bool(await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", _checked(name)))
    finally:
        await conn.close()


_REUSED_RE = re.compile(r"^Reused from v(\d+)")

# Databases this process has already brought to the current schema (checked once per process, see ensure_migrated).
_migrated: set[str] = set()


async def _migrate_v1_to_v2(conn: asyncpg.Connection, name: str) -> None:
    """Turn the old model (a profile-wide version v1, v2, ... holding the screens of one Generate) into the new one
    (every screen has its own versions). Nothing is deleted:

      - every old run becomes a generation event (seq_no = its old version number);
      - every screen stored in a run becomes a screen version, numbered per screen in the order of the old runs;
      - a screen that an old run only REUSED (a parent copied in, message 'Reused from vN') is linked to the screen
        version it came from instead of becoming a duplicate version; its copied rows stay where they were, just not
        attached to any screen version, so old downloads of that run are unchanged;
      - the latest version of each screen becomes its current version.

    Runs inside the caller's transaction and uses plain SQL only (this connection has no JSONB codec)."""
    await conn.execute("UPDATE dd_runs SET seq_no = version_no WHERE seq_no IS NULL")
    runs = await conn.fetch("SELECT id, version_no FROM dd_runs ORDER BY version_no, id")
    if not runs:
        logger.info("profile_db: %s upgraded to schema v2 (no data to convert)", name)
        return

    rows_before = int(await conn.fetchval("SELECT COUNT(*) FROM dd_rows") or 0)
    made: dict[tuple[int, str], int] = {}   # (old version number, screen key) -> screen version id
    n_versions = n_reused = n_failed = 0

    for run in runs:
        links = await conn.fetch(
            "SELECT id, screen, screen_id, status, message FROM dd_run_screens WHERE run_id = $1 ORDER BY id", run["id"]
        )
        for s in links:
            key = screen_key(s["screen_id"], s["screen"])
            if s["status"] != "ok":
                await conn.execute("UPDATE dd_run_screens SET action = 'failed', rows_added = 0 WHERE id = $1", s["id"])
                n_failed += 1
                continue

            m = _REUSED_RE.match(s["message"] or "")
            source_id = made.get((int(m.group(1)), key)) if m else None
            if source_id is not None:
                await conn.execute(
                    "UPDATE dd_run_screens SET action = 'reused', screen_version_id = $2, rows_added = 0 WHERE id = $1",
                    s["id"], source_id,
                )
                made[(run["version_no"], key)] = source_id
                n_reused += 1
                continue

            version_no = await conn.fetchval(
                "SELECT COALESCE(MAX(version_no), 0) + 1 FROM dd_screen_versions WHERE screen_key = $1", key
            )
            sv_id = await conn.fetchval(
                """
                INSERT INTO dd_screen_versions (screen_key, screen, screen_id, feature_id, feature_name, module, kms_module,
                                                data_template, resolved_via, fields_source, fields, apm_ready, version_no,
                                                is_current, row_count, status, created_run_id, created_at, updated_at)
                SELECT $1, s.screen, s.screen_id, s.feature_id, s.feature_name, s.module, s.kms_module,
                       s.data_template, s.resolved_via, s.fields_source, s.fields, s.apm_ready, $2,
                       FALSE, (SELECT COUNT(*) FROM dd_rows x WHERE x.run_screen_id = s.id), 'ok', s.run_id,
                       COALESCE(r.started_at, NOW()), COALESCE(r.finished_at, r.started_at, NOW())
                FROM dd_run_screens s JOIN dd_runs r ON r.id = s.run_id
                WHERE s.id = $3
                RETURNING id
                """,
                key, version_no, s["id"],
            )
            await conn.execute(
                "UPDATE dd_run_screens SET action = 'new_version', screen_version_id = $2, "
                "rows_added = (SELECT COUNT(*) FROM dd_rows WHERE run_screen_id = $1) WHERE id = $1",
                s["id"], sv_id,
            )
            await conn.execute("UPDATE dd_rows SET screen_version_id = $2 WHERE run_screen_id = $1", s["id"], sv_id)
            made[(run["version_no"], key)] = sv_id
            n_versions += 1

    # the latest version of every screen is its current one
    await conn.execute(
        """
        UPDATE dd_screen_versions v SET is_current = TRUE
        FROM (SELECT screen_key, MAX(version_no) AS mv FROM dd_screen_versions GROUP BY screen_key) m
        WHERE v.screen_key = m.screen_key AND v.version_no = m.mv
        """
    )

    # verify before committing: nothing may be lost or counted twice
    rows_after = int(await conn.fetchval("SELECT COUNT(*) FROM dd_rows") or 0)
    attached = int(await conn.fetchval("SELECT COUNT(*) FROM dd_rows WHERE screen_version_id IS NOT NULL") or 0)
    counted = int(await conn.fetchval("SELECT COALESCE(SUM(row_count), 0) FROM dd_screen_versions") or 0)
    unattached = rows_after - attached
    logger.info(
        "profile_db: %s upgraded to schema v2: %d generation event(s), %d screen version(s) created, %d reused link(s), "
        "%d failed link(s); rows before=%d after=%d, attached to a version=%d, copies of reused parents left in place=%d",
        name, len(runs), n_versions, n_reused, n_failed, rows_before, rows_after, attached, unattached,
    )
    if rows_before != rows_after or attached != counted:
        raise RuntimeError(
            f"Migration check failed for {name}: rows before={rows_before}, after={rows_after}, "
            f"attached={attached}, counted in versions={counted}. Nothing was changed."
        )


async def _migrate(name: str) -> None:
    """Create or upgrade the tables of one profile database, in one transaction (all or nothing)."""
    conn = await asyncpg.connect(**connection_kwargs(name), timeout=15)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _MIGRATION_LOCK_KEY)
            await conn.execute(PROFILE_DB_DDL)
            done = await conn.fetchval("SELECT 1 FROM dd_schema_version WHERE version = $1", SCHEMA_VERSION)
            if not done:
                await _migrate_v1_to_v2(conn, name)
                await conn.execute(
                    "INSERT INTO dd_schema_version (version) VALUES ($1) ON CONFLICT DO NOTHING", SCHEMA_VERSION
                )
    finally:
        await conn.close()


async def ensure_migrated(name: str) -> None:
    """Bring one existing profile database up to the current schema, once per process. Cheap afterwards."""
    _checked(name)
    if name in _migrated:
        return
    async with _lock_for(name):
        if name in _migrated:
            return
        await _migrate(name)
        _migrated.add(name)


async def create_database(name: str) -> bool:
    """Create the database if missing and make sure its tables exist. Returns True if it was newly created."""
    async with _lock_for(name):
        created = False
        conn = await _admin_connection()
        try:
            exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", _checked(name))
            if not exists:
                try:
                    await conn.execute(f"CREATE DATABASE {_quote(name)}")
                    created = True
                    logger.info("profile_db: created database %s", name)
                except asyncpg.DuplicateDatabaseError:
                    pass  # another worker won the race -- fine
        finally:
            await conn.close()
        await _migrate(name)
        _migrated.add(name)
        return created


async def drop_database(name: str) -> bool:
    """Drop the profile database and check that it is really gone. Returns True when it no longer exists
    (also when it never existed). RAISES if it is still there afterwards, so the caller can tell the user instead
    of leaving a database nobody knows about."""
    _checked(name)
    async with _lock_for(name):
        await close_profile_pool(name)
        _migrated.discard(name)
        conn = await _admin_connection()
        try:
            last_error: Exception | None = None
            for attempt in range(1, 4):
                # kick every other session out first (works on every Postgres version; other workers may hold pools)
                try:
                    await conn.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()",
                        name,
                    )
                except Exception as e:  # noqa: BLE001 -- not allowed to terminate: DROP below may still work
                    logger.warning("profile_db: could not terminate sessions of %s: %s", name, e)
                try:
                    try:
                        await conn.execute(f"DROP DATABASE IF EXISTS {_quote(name)} WITH (FORCE)")  # Postgres 13+
                    except asyncpg.PostgresSyntaxError:
                        await conn.execute(f"DROP DATABASE IF EXISTS {_quote(name)}")
                except Exception as e:  # noqa: BLE001 -- retried, then reported below
                    last_error = e
                    logger.warning("profile_db: drop of %s failed (attempt %d): %s", name, attempt, e)
                    await asyncio.sleep(0.5 * attempt)
                    continue
                if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
                    logger.info("profile_db: dropped database %s", name)
                    return True
                await asyncio.sleep(0.5 * attempt)
            reason = f"{type(last_error).__name__}: {last_error}" if last_error else "it still exists after the drop"
            raise RuntimeError(f"Could not drop database {name}: {reason}")
        finally:
            await conn.close()


class DatabaseNameError(ValueError):
    """The wanted database name is not allowed (bad characters, too long) or is already used."""


_SUFFIX_RE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
MAX_SUFFIX = 58  # ddp_ + 58 = 62 characters, inside Postgres' 63-character limit


def full_name_from_input(text: str | None) -> str:
    """What the person typed -> the full database name. 'Healthcare Demo', 'healthcare_demo' and 'ddp_healthcare_demo'
    all become ddp_healthcare_demo. Raises DatabaseNameError with a message the UI can show as it is."""
    raw = (text or "").strip().lower()
    if raw.startswith(NAME_PREFIX):
        raw = raw[len(NAME_PREFIX):]
    raw = re.sub(r"\s+", "_", raw)
    if not raw:
        raise DatabaseNameError("Type a name for the database.")
    if len(raw) > MAX_SUFFIX:
        raise DatabaseNameError(f"The name is too long: at most {MAX_SUFFIX} characters after ddp_.")
    if not _SUFFIX_RE.match(raw):
        raise DatabaseNameError(
            "Use only lowercase letters, digits and single underscores (no spaces, dashes or other symbols, "
            "and no underscore at the start or the end)."
        )
    return NAME_PREFIX + raw


async def suggest_free_name(profile_id: str) -> str:
    """The clean name this profile's database should have: ddp_<profile name>, with _2, _3 ... only if that is taken by
    another profile or another database. The profile's own current database does not count as taken."""
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT name, db_name FROM ddpa_profiles WHERE id = $1", profile_id)
        if row is None:
            raise LookupError(f"Profile {profile_id!r} not found")
        base = f"{NAME_PREFIX}{slugify_name(row['name'], 50)}"
        taken = {r["db_name"] for r in await conn.fetch(
            "SELECT db_name FROM ddpa_profiles WHERE db_name IS NOT NULL AND id <> $1", profile_id)}
        taken |= {r["datname"] for r in await conn.fetch("SELECT datname FROM pg_database WHERE datname LIKE 'ddp\\_%'")}
    taken.discard(row["db_name"])
    candidate, n = base, 1
    while candidate in taken:
        n += 1
        candidate = f"{base}_{n}"
    return candidate


async def rename_database(old: str, new: str) -> None:
    """ALTER DATABASE old RENAME TO new, with every connection of this app to it closed first (Postgres refuses to
    rename a database that has sessions). Nothing is copied: the data stays exactly where it is. Raises
    DatabaseNameError when `new` already exists, RuntimeError when the rename could not be done."""
    _checked(old)
    _checked(new)
    first, second = sorted((old, new))
    async with _lock_for(first), _lock_for(second):
        await close_profile_pool(old)
        _migrated.discard(old)
        conn = await _admin_connection()
        try:
            if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", old):
                raise RuntimeError(f"The database {old} does not exist on the server.")
            if await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", new):
                raise DatabaseNameError(f"A database called {new} already exists. Choose another name.")
            last_error: Exception | None = None
            for attempt in range(1, 4):
                try:
                    await conn.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()",
                        old,
                    )
                except Exception as e:  # noqa: BLE001 -- not allowed to terminate: the rename below may still work
                    logger.warning("profile_db: could not terminate sessions of %s: %s", old, e)
                try:
                    await conn.execute(f"ALTER DATABASE {_quote(old)} RENAME TO {_quote(new)}")
                except Exception as e:  # noqa: BLE001 -- retried, then reported below
                    last_error = e
                    logger.warning("profile_db: rename %s -> %s failed (attempt %d): %s", old, new, attempt, e)
                    await asyncio.sleep(0.5 * attempt)
                    continue
                if await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", new):
                    _migrated.add(new)
                    logger.info("profile_db: renamed database %s -> %s", old, new)
                    return
                await asyncio.sleep(0.5 * attempt)
            reason = f"{type(last_error).__name__}: {last_error}" if last_error else "the new name did not appear"
            raise RuntimeError(f"Could not rename {old} to {new}: {reason}")
        finally:
            await conn.close()


async def list_profile_databases() -> list[str]:
    conn = await _admin_connection()
    try:
        rows = await conn.fetch("SELECT datname FROM pg_database WHERE datname LIKE 'ddp\\_%' ORDER BY datname")
        return [r["datname"] for r in rows]
    finally:
        await conn.close()


# ── per-profile connection pools (small, least-recently-used) ─────────────────

_pools: "OrderedDict[str, asyncpg.Pool]" = OrderedDict()


async def get_profile_pool(name: str) -> asyncpg.Pool:
    _checked(name)
    pool = _pools.get(name)
    if pool is not None:
        _pools.move_to_end(name)
        return pool
    # A database created before per-screen versions is upgraded here, the first time it is opened.
    await ensure_migrated(name)
    pool = await asyncpg.create_pool(
        **connection_kwargs(name),
        min_size=0, max_size=POOL_MAX_SIZE,
        max_inactive_connection_lifetime=60,
        init=_init_connection,
    )
    existing = _pools.get(name)
    if existing is not None:  # another request opened it while this one was waiting
        await pool.close()
        _pools.move_to_end(name)
        return existing
    _pools[name] = pool
    while len(_pools) > MAX_OPEN_POOLS:
        old_name, old_pool = _pools.popitem(last=False)
        await old_pool.close()
        logger.info("profile_db: closed idle pool for %s", old_name)
    return pool


async def close_profile_pool(name: str) -> None:
    pool = _pools.pop(name, None)
    if pool is not None:
        try:
            await asyncio.wait_for(pool.close(), timeout=10)
        except Exception:  # noqa: BLE001 -- a stuck connection must not block a drop
            pool.terminate()


async def close_all_pools() -> None:
    for name in list(_pools):
        await close_profile_pool(name)


# ── control-plane bookkeeping (ddpa_profiles) ─────────────────────────────────

async def _set_status(profile_id: str, status: str, error: str | None = None, db_name: str | None = None, created: bool = False) -> None:
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE ddpa_profiles SET
                db_status = $2,
                db_error = $3,
                db_name = COALESCE($4, db_name),
                db_created_at = CASE WHEN $5 THEN NOW() ELSE db_created_at END
            WHERE id = $1
            """,
            profile_id, status, error, db_name, created,
        )


async def ensure_profile_db(profile_id: str) -> dict:
    """Make sure this profile's database exists and is migrated. Never raises: a failure is recorded on the
    profile (db_status='error' + db_error) so the UI can show it and offer Retry.
    Returns {"db_name", "db_status", "db_error"}."""
    name: str | None = None
    try:
        name = await _claim_db_name(profile_id)
        await _set_status(profile_id, "creating", None, name)
        created = await create_database(name)
        await _set_status(profile_id, "ready", None, name, created)
        return {"db_name": name, "db_status": "ready", "db_error": None}
    except Exception as e:  # noqa: BLE001 -- report, don't crash the profile save
        logger.exception("profile_db: could not prepare database %s for profile %s", name, profile_id)
        msg = f"{type(e).__name__}: {e}"
        try:
            await _set_status(profile_id, "error", msg[:500], name)
        except Exception:  # noqa: BLE001
            logger.exception("profile_db: could not record the error on profile %s", profile_id)
        return {"db_name": name, "db_status": "error", "db_error": msg[:500]}


async def backfill_profile_dbs() -> None:
    """On startup: give every profile that has no ready database one, upgrade the ready ones to the current schema,
    and report leftover databases."""
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT id, db_name, db_status FROM ddpa_profiles")
        known = {r["db_name"] or db_name_for(r["id"]) for r in rows}
        for r in rows:
            if r["db_status"] != "ready":
                logger.info("profile_db: backfill for profile %s (status=%s)", r["id"], r["db_status"])
                await ensure_profile_db(r["id"])
            else:
                try:
                    await ensure_migrated(r["db_name"] or db_name_for(r["id"]))
                except Exception:  # noqa: BLE001 -- one broken database must not stop the others
                    logger.exception("profile_db: could not upgrade the database of profile %s", r["id"])
        orphans = [d for d in await list_profile_databases() if d not in known]
        if orphans:
            logger.warning("profile_db: databases with no profile (not dropped automatically): %s", orphans)
    except Exception:  # noqa: BLE001
        logger.exception("profile_db: startup backfill failed")
