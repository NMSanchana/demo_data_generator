"""
Saved APM targets: the databases rows can be pushed to.

A target holds NO secret. It is only where to log in and which database/user to log in as:

    name           what the person calls it (unique)
    server         one approved APM environment: qcws | qcls | dev
    database_name  the ConnectionName sent to the login
    user_code      the UserCode sent to the login

The password is typed at push time and never stored (service/apm_auth.py).
Targets are shared by everyone who uses this platform, like the other ddpa_* tables.
"""

import logging
import uuid

from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

# Every company APM environment exposes the same authentication route.  The browser supplies only one of these keys;
# it can never choose an arbitrary URL.
LOGIN_PATH = "/fws/Authentication/AuthenticateUserNative"
APM_SERVERS = {
    "qcws": {"label": "QCWS", "host": "https://api-qcws.goodbookserp.in"},
    "qcls": {"label": "QCLS", "host": "https://api-qcls.goodbookserp.in"},
    "dev": {"label": "DEV", "host": "https://api-dev.goodbookserp.in"},
}


class TargetError(ValueError):
    """A target the person described cannot be saved. The message is written for the person."""


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _server_key(value: object) -> str:
    key = str(value or "").strip().lower()
    if key not in APM_SERVERS:
        raise TargetError("Choose a valid APM server: QCWS, QCLS or DEV.")
    return key


def _connection(server: str) -> dict:
    item = APM_SERVERS[server]
    return {"api_host": item["host"], "login_url": f"{item['host']}{LOGIN_PATH}"}


def _to_dict(row) -> dict:
    server = _server_key(row["server"])
    return {
        "id": row["id"],
        "name": row["name"],
        "server": server,
        "server_label": APM_SERVERS[server]["label"],
        "database_name": row["database_name"],
        "user_code": row["user_code"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


def _to_connection_target(row) -> dict:
    """A saved target plus URLs derived only from its approved server key; never return these implementation URLs to UI."""
    target = _to_dict(row)
    target.update(_connection(target["server"]))
    return target


def validate(data: dict) -> dict:
    """The cleaned fields, or TargetError saying what to fix."""
    out: dict = {}
    for key, label in (
        ("name", "Name"),
        ("database_name", "Database name"),
        ("user_code", "User code"),
    ):
        value = str(data.get(key) or "").strip()
        if not value:
            raise TargetError(f"{label} is required.")
        out[key] = value

    out["server"] = _server_key(data.get("server"))
    # Kept only for backwards-compatible reads of older target rows. New targets never accept browser-provided DTO fields.
    out["header_overrides"] = {}
    return out


async def list_targets() -> list[dict]:
    async with get_pool().acquire() as conn:
        rows = await conn.fetch("SELECT * FROM ddpa_apm_targets ORDER BY lower(name)")
    return [_to_dict(r) for r in rows]


async def count_targets() -> int:
    async with get_pool().acquire() as conn:
        return int(await conn.fetchval("SELECT COUNT(*) FROM ddpa_apm_targets"))


async def get_target(target_id: str) -> dict | None:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM ddpa_apm_targets WHERE id = $1", target_id)
    return _to_connection_target(row) if row else None


async def _name_taken(conn, name: str, except_id: str | None) -> bool:
    found = await conn.fetchval(
        "SELECT 1 FROM ddpa_apm_targets WHERE lower(name) = lower($1) AND id <> $2",
        name, except_id or "",
    )
    return bool(found)


async def create_target(data: dict) -> dict:
    clean = validate(data)
    target_id = uuid.uuid4().hex[:12]
    async with get_pool().acquire() as conn:
        if await _name_taken(conn, clean["name"], None):
            raise TargetError(f"A target named '{clean['name']}' already exists.")
        row = await conn.fetchrow(
            """
            INSERT INTO ddpa_apm_targets (id, name, server, login_url, api_host, database_name, user_code, header_overrides)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
            RETURNING *
            """,
            target_id, clean["name"], clean["server"], _connection(clean["server"])["login_url"],
            _connection(clean["server"])["api_host"], clean["database_name"], clean["user_code"], clean["header_overrides"],
        )
    logger.info("APM target created: %s (%s / %s)", clean["name"], clean["server"], clean["database_name"])
    return _to_dict(row)


async def update_target(target_id: str, data: dict) -> dict | None:
    clean = validate(data)
    async with get_pool().acquire() as conn:
        if await _name_taken(conn, clean["name"], target_id):
            raise TargetError(f"A target named '{clean['name']}' already exists.")
        row = await conn.fetchrow(
            """
            UPDATE ddpa_apm_targets
               SET name = $2, server = $3, login_url = $4, api_host = $5, database_name = $6, user_code = $7,
                   header_overrides = $8::jsonb, updated_at = NOW()
             WHERE id = $1
            RETURNING *
            """,
            target_id, clean["name"], clean["server"], _connection(clean["server"])["login_url"],
            _connection(clean["server"])["api_host"], clean["database_name"], clean["user_code"], clean["header_overrides"],
        )
    return _to_dict(row) if row else None


async def delete_target(target_id: str) -> bool:
    async with get_pool().acquire() as conn:
        result = await conn.execute("DELETE FROM ddpa_apm_targets WHERE id = $1", target_id)
    return result.endswith(" 1")
