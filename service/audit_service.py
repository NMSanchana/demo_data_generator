"""
Change history ("audit log") in the main platform database (table ddpa_audit_log).

Every change to a profile, dimension, rule, target, release or generation is one row: when, what kind of thing,
which one, what happened, a plain-language summary and, optionally, the state before and after.

How to write an entry
  - Inside the transaction of the change itself (so the history can never disagree with the data):

        async with pool.acquire() as conn:
            async with conn.transaction():
                ... the change ...
                await audit_service.log(conn=conn, entity_type="rule", action="created", summary="...")

  - Without a connection (a change that has no transaction of its own): leave conn out and log() takes one
    from the pool.

log() raises on a database error. That is intended when it runs inside the change's transaction: if the history
cannot be written, the change is rolled back too.

There is no login yet, so `actor` stays NULL; the column is there for when there is one.
"""

import logging
from datetime import datetime
from typing import Any

import asyncpg
from fastapi.encoders import jsonable_encoder

from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

# What the History page can filter on. Kept here so the backend and the filters stay in step.
ENTITY_TYPES = (
    "profile", "dimension", "dimension_value", "dimension_order", "rule", "rules_bulk",
    "target", "release", "generation", "system",
)
ACTIONS = ("created", "updated", "deleted", "applied", "removed", "generated", "restored")

MAX_SUMMARY_CHARS = 500

_INSERT_SQL = """
INSERT INTO ddpa_audit_log (actor, entity_type, entity_id, entity_name, action, summary, profile_id, before, after, meta)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb, $10::jsonb)
RETURNING id
"""


def _clean(value: Any) -> Any:
    """Make a value safe for a JSONB column (datetimes, Decimals, records ...). None stays None."""
    return None if value is None else jsonable_encoder(value)


async def log(
    *,
    entity_type: str,
    action: str,
    summary: str,
    entity_id: str | None = None,
    entity_name: str | None = None,
    profile_id: str | None = None,
    before: Any = None,
    after: Any = None,
    meta: dict | None = None,
    actor: str | None = None,
    conn: asyncpg.Connection | None = None,
) -> int:
    """Write one history entry and return its id. Pass `conn` to write inside the caller's transaction."""
    args = (
        actor,
        entity_type,
        None if entity_id is None else str(entity_id),
        entity_name,
        action,
        (summary or "")[:MAX_SUMMARY_CHARS],
        profile_id,
        _clean(before),
        _clean(after),
        _clean(meta) or {},
    )
    if conn is not None:
        return await conn.fetchval(_INSERT_SQL, *args)
    async with get_pool().acquire() as own:
        return await own.fetchval(_INSERT_SQL, *args)


async def entry_exists(entity_type: str, entity_id: str, action: str) -> bool:
    """True when this entity already has an entry for this action (used to avoid logging a release twice)."""
    async with get_pool().acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT 1 FROM ddpa_audit_log WHERE entity_type = $1 AND entity_id = $2 AND action = $3 LIMIT 1",
            entity_type, str(entity_id), action,
        ))


# ── readable names for summaries ──────────────────────────────────────────────

def pretty_id(raw: str | None) -> str:
    """'dim-industry' -> 'Industry'. Only a fallback for ids whose real name the backend does not know
    (the built-in dimensions and their starter values live in the frontend)."""
    text = str(raw or "")
    for prefix in ("dim-", "dimension-"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    return text.replace("-", " ").replace("_", " ").strip().title() or str(raw or "")


class Names:
    """Looks up readable names for dimension and value ids: first what the caller sent along (`context`), then the
    custom dimensions and values stored in the database, then a prettified id.

    context (optional, sent by the frontend): {"dimensionNames": {id: name}, "valueNames": {id: name},
                                               "featureNames": {id: name}}"""

    def __init__(self, dims: dict[str, str], values: dict[str, str], context: dict | None = None) -> None:
        ctx = context if isinstance(context, dict) else {}
        self._dims = {**dims, **{str(k): str(v) for k, v in (ctx.get("dimensionNames") or {}).items()}}
        self._values = {**values, **{str(k): str(v) for k, v in (ctx.get("valueNames") or {}).items()}}
        self._features = {str(k): str(v) for k, v in (ctx.get("featureNames") or {}).items()}

    def dimension(self, dim_id: str | None) -> str:
        return self._dims.get(str(dim_id)) or pretty_id(dim_id)

    def value(self, value_id: str | None) -> str:
        return self._values.get(str(value_id)) or str(value_id or "")

    def feature(self, feature_id: str | None) -> str:
        return self._features.get(str(feature_id)) or str(feature_id or "")


async def load_names(conn: asyncpg.Connection, context: dict | None = None) -> Names:
    """Names for summaries, read with the caller's connection (the tables are small)."""
    dims = {r["id"]: r["name"] for r in await conn.fetch("SELECT id, name FROM ddpa_dimensions")}
    values = {r["id"]: r["name"] for r in await conn.fetch("SELECT id, name FROM ddpa_dimension_values")}
    return Names(dims, values, context)


# ── reading ───────────────────────────────────────────────────────────────────

def _where(
    profile_id: str | None,
    entity_type: str | None,
    action: str | None,
    q: str | None,
    date_from: datetime | None,
    date_to: datetime | None,
    exclude_action: str | None = None,
) -> tuple[str, list]:
    conds: list[str] = []
    args: list = []

    def add(sql: str, value: Any) -> None:
        args.append(value)
        conds.append(sql.replace("?", f"${len(args)}"))

    if profile_id:
        add("profile_id = ?", profile_id)
    if entity_type:
        add("entity_type = ?", entity_type)
    if action:
        add("action = ?", action)
    if exclude_action:
        add("action <> ?", exclude_action)
    if q and q.strip():
        add("position(?::text in lower(coalesce(summary, '') || ' ' || coalesce(entity_name, '') || ' ' || coalesce(entity_id, ''))) > 0", q.strip().lower())
    if date_from is not None:
        add("at >= ?", date_from)
    if date_to is not None:
        add("at <= ?", date_to)
    return (" WHERE " + " AND ".join(conds)) if conds else "", args


async def list_log(
    *,
    profile_id: str | None = None,
    entity_type: str | None = None,
    action: str | None = None,
    q: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    exclude_action: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """History entries, newest first. exclude_action leaves out one kind of action (e.g. "generated")."""
    where, args = _where(profile_id, entity_type, action, q, date_from, date_to, exclude_action)
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    sql = (
        "SELECT id, at, actor, entity_type, entity_id, entity_name, action, summary, profile_id, before, after, meta "
        f"FROM ddpa_audit_log{where} ORDER BY at DESC, id DESC LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}"
    )
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(sql, *args, limit, offset)
    return [dict(r) for r in rows]


async def count_log(
    *,
    profile_id: str | None = None,
    entity_type: str | None = None,
    action: str | None = None,
    q: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    exclude_action: str | None = None,
) -> int:
    where, args = _where(profile_id, entity_type, action, q, date_from, date_to, exclude_action)
    async with get_pool().acquire() as conn:
        return int(await conn.fetchval(f"SELECT COUNT(*) FROM ddpa_audit_log{where}", *args) or 0)