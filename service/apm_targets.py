"""
Saved APM targets: the databases rows can be pushed to.

A target holds NO secret. It is only where to log in and which database/user to log in as:

    name           what the person calls it (unique)
    login_url      the APM login endpoint, e.g. https://api-qcws.example.com/fws/Authentication/AuthenticateUserNative
    api_host       the APM server rows are posted to, e.g. https://api-dev.example.com   (scheme://host, no module path)
    database_name  the ConnectionName sent to the login
    user_code      the UserCode sent to the login
    header_overrides  optional {Login-header field: value} that wins over what service/apm_auth.py builds
                      (for values that differ per server, e.g. BaseUri)

The password is typed at push time and never stored (service/apm_auth.py).
Targets are shared by everyone who uses this platform, like the other ddpa_* tables.
"""

import json
import logging
import uuid
from urllib.parse import urlparse

from service.postgres_client import get_pool

logger = logging.getLogger(__name__)


class TargetError(ValueError):
    """A target the person described cannot be saved. The message is written for the person."""


def _url_ok(value: str) -> bool:
    p = urlparse(value)
    return p.scheme in ("http", "https") and bool(p.netloc)


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _to_dict(row) -> dict:
    overrides = row["header_overrides"]
    if isinstance(overrides, str):  # only if the JSONB codec is not registered on this connection
        try:
            overrides = json.loads(overrides)
        except ValueError:
            overrides = {}
    return {
        "id": row["id"],
        "name": row["name"],
        "login_url": row["login_url"],
        "api_host": row["api_host"],
        "database_name": row["database_name"],
        "user_code": row["user_code"],
        "header_overrides": overrides if isinstance(overrides, dict) else {},
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


def validate(data: dict) -> dict:
    """The cleaned fields, or TargetError saying what to fix."""
    out: dict = {}
    for key, label in (
        ("name", "Name"),
        ("login_url", "Login URL"),
        ("api_host", "API host"),
        ("database_name", "Database name"),
        ("user_code", "User code"),
    ):
        value = str(data.get(key) or "").strip()
        if not value:
            raise TargetError(f"{label} is required.")
        out[key] = value

    out["login_url"] = out["login_url"].rstrip()
    if not _url_ok(out["login_url"]):
        raise TargetError("Login URL must be a full address starting with http:// or https://.")
    if not _url_ok(out["api_host"]):
        raise TargetError("API host must be a full address starting with http:// or https://.")
    # Only scheme://host[:port]: the module part of the address (/sms, /as, ...) is added per screen. So a pasted
    # documentation address (.../sms/GB5Documentation/index.html) or a trailing slash is cut back to the server.
    parts = urlparse(out["api_host"])
    out["api_host"] = f"{parts.scheme}://{parts.netloc}"

    overrides = data.get("header_overrides") or {}
    if not isinstance(overrides, dict) or not all(isinstance(k, str) and k for k in overrides):
        raise TargetError("Extra Login header fields must be a JSON object, like {\"BaseUri\": \"server:81\"}.")
    try:
        json.dumps(overrides)
    except (TypeError, ValueError):
        raise TargetError("Extra Login header fields must be plain JSON values.")
    out["header_overrides"] = overrides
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
    return _to_dict(row) if row else None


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
            INSERT INTO ddpa_apm_targets (id, name, login_url, api_host, database_name, user_code, header_overrides)
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
            RETURNING *
            """,
            target_id, clean["name"], clean["login_url"], clean["api_host"], clean["database_name"],
            clean["user_code"], clean["header_overrides"],
        )
    logger.info("APM target created: %s (%s / %s)", clean["name"], clean["api_host"], clean["database_name"])
    return _to_dict(row)


async def update_target(target_id: str, data: dict) -> dict | None:
    clean = validate(data)
    async with get_pool().acquire() as conn:
        if await _name_taken(conn, clean["name"], target_id):
            raise TargetError(f"A target named '{clean['name']}' already exists.")
        row = await conn.fetchrow(
            """
            UPDATE ddpa_apm_targets
               SET name = $2, login_url = $3, api_host = $4, database_name = $5, user_code = $6,
                   header_overrides = $7::jsonb, updated_at = NOW()
             WHERE id = $1
            RETURNING *
            """,
            target_id, clean["name"], clean["login_url"], clean["api_host"], clean["database_name"],
            clean["user_code"], clean["header_overrides"],
        )
    return _to_dict(row) if row else None


async def delete_target(target_id: str) -> bool:
    async with get_pool().acquire() as conn:
        result = await conn.execute("DELETE FROM ddpa_apm_targets WHERE id = $1", target_id)
    return result.endswith(" 1")