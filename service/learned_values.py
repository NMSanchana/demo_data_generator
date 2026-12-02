"""
Values the DATABASE needs but the generated row does not carry, learned by trying.

Why this exists
---------------
APM's save schema has many more fields than a generated row (a User has ~110). Fields the row does not cover are simply
not sent, and APM's database sometimes needs one of them:

    The INSERT statement conflicted with the CHECK constraint "CKMLEAVE_SOURCETYPE" ... table "dbo.MLEAVE", column 'SOURCETYPE'
    Cannot insert the value NULL into column 'UOMTYPENAME', table '...MUOM'

For a field that is NOT business data (a source type, a mode flag, a status code) the system tries a short list of
candidate values until APM accepts one, and keeps the accepted value (Postgres, memory fallback) per APM schema and
field, so the same problem never costs another attempt for any user.

Rules that keep this honest
---------------------------
  * Only fields the row did NOT supply (or that the system filled from the login) are ever probed. A value that came
    from the generated row is business data and is never replaced by a guess.
  * Candidates are the smallest harmless values: 0, 1, 2, 3, then the swagger enum values; booleans false/true; empty
    text for a text field that must not be empty; the current time for a date.
  * Every value sent this way is reported as UNVERIFIED: it satisfies the database rule, but its business meaning is
    not confirmed.

Nothing here raises into the caller.
"""

import logging
from typing import Any

from service import column_limits, field_types
from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

MAX_PROBES_PER_FIELD = 12

_MEMORY: dict[str, dict[str, Any]] = {}  # schema_norm -> {field_norm: value}   (used when Postgres is unavailable)


# ---------------------------------------------------------------------------
# Learned values (Postgres, with a memory fallback)
# ---------------------------------------------------------------------------

async def load(schema_name: str | None) -> dict[str, Any]:
    """{normalised field name: the value APM accepted} learned so far for this APM schema."""
    if not schema_name:
        return {}
    key = column_limits.norm(schema_name)
    out = dict(_MEMORY.get(key, {}))
    try:
        async with get_pool().acquire() as conn:
            rows = await conn.fetch("SELECT field_norm, value FROM ddpa_learned_values WHERE schema_norm = $1", key)
        for r in rows:
            out[r["field_norm"]] = r["value"]
    except Exception as e:  # noqa: BLE001
        logger.warning("learned_values.load failed (continuing with in-memory values only): %s", e)
    return out


async def learn(schema_name: str | None, field_name: str, value, reason: str | None = None, source: str = "probe") -> None:
    """Remember that APM accepted `value` for `field_name` of `schema_name`."""
    if not schema_name or not field_name:
        return
    skey, fkey = column_limits.norm(schema_name), column_limits.norm(field_name)
    _MEMORY.setdefault(skey, {})[fkey] = value
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ddpa_learned_values (schema_norm, field_norm, schema_name, field_name, value, reason, learned_from)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (schema_norm, field_norm) DO UPDATE SET
                    value = EXCLUDED.value,
                    reason = EXCLUDED.reason,
                    learned_from = EXCLUDED.learned_from,
                    updated_at = NOW()
                """,
                skey, fkey, schema_name, field_name, value, reason, source,  # the pool's JSONB codec encodes it
            )
        logger.info("learned_values: %s.%s accepts %r (%s)", schema_name, field_name, value, reason or source)
    except Exception as e:  # noqa: BLE001
        logger.warning("learned_values.learn failed (kept in memory only): %s", e)


async def forget(schema_name: str | None, field_name: str) -> None:
    """Drop a learned value that APM now rejects, so it is probed again."""
    if not schema_name or not field_name:
        return
    skey, fkey = column_limits.norm(schema_name), column_limits.norm(field_name)
    _MEMORY.get(skey, {}).pop(fkey, None)
    try:
        async with get_pool().acquire() as conn:
            await conn.execute("DELETE FROM ddpa_learned_values WHERE schema_norm = $1 AND field_norm = $2", skey, fkey)
    except Exception as e:  # noqa: BLE001
        logger.warning("learned_values.forget failed: %s", e)


# ---------------------------------------------------------------------------
# Which fields may be probed, and with what
# ---------------------------------------------------------------------------

# Fields that are bookkeeping by their very name; these may be probed even when the row happened to carry a value.
_SYSTEM_TOKENS = (
    "sourcetype", "screenoperationmode", "operationmode", "sortorder", "version", "status", "isactive", "isdeleted",
    "createdby", "modifiedby", "createdon", "modifiedon", "tenantid", "tenantname", "recordstate", "rowversion",
)


def is_system_like(field_name: str) -> bool:
    n = column_limits.norm(field_name)
    return any(n.endswith(t) for t in _SYSTEM_TOKENS)


def may_probe(field_name: str, from_row: bool) -> bool:
    """A field the row supplied is business data, unless its name says it is bookkeeping."""
    return (not from_row) or is_system_like(field_name)


def _same(a, b) -> bool:
    """Equality that does not treat True as 1."""
    return type(a) is type(b) and a == b


def candidates(field_name: str, meta: dict | None) -> list:
    """The values to try for `field_name`, in order. Types follow the swagger type of the field."""
    meta = meta or {}
    ftype = (meta.get("type") or "").lower()
    fmt = (meta.get("format") or "").lower()
    out: list = []

    def add(v):
        if not any(_same(v, x) for x in out):
            out.append(v)

    enum = [v for v in (meta.get("enum") or []) if v is not None]

    if ftype == "boolean":
        add(False)
        add(True)
    elif ftype in ("integer", "number"):
        for v in (0, 1, 2, 3):
            add(v)
        for v in enum:
            add(v)
    elif ftype == "string" and fmt in ("date-time", "date"):
        add(field_types.now_iso())
    elif ftype == "string":
        # A text field is only filled with the empty text (NOT NULL is satisfied by "", no meaning is invented), or with
        # a code the swagger itself lists.
        add("")
        for v in enum:
            add(str(v))
    else:
        for v in (0, 1, 2, 3):
            add(v)
        for v in enum:
            add(v)
    return out[:MAX_PROBES_PER_FIELD]


def next_candidate(field_name: str, meta: dict | None, tried: list):
    """(found, value): the first candidate not tried yet."""
    for c in candidates(field_name, meta):
        if not any(_same(c, t) for t in tried):
            return True, c
    return False, None