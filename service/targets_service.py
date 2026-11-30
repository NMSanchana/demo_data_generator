"""CRUD for targets.

A target is just a name and an environment (dev / demo / uat) that is stored with each run, so History can
show where a version was meant for. It holds no connection settings: the backend saves to the one APM host
set in .env.

Databases created before this change still have the old extra columns (db_url, api_base_url, auth_style,
rate_limit_per_min, metadata_schema, mode, workspace_id, protection, db_kind). They all have defaults or are
nullable, so they are simply left alone and never read.

Every change is written to the change history (service/audit_service.py) in the same transaction as the change.
"""
from service import audit_service
from service.postgres_client import get_pool


async def list_targets() -> list[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, environment, is_default, created_at FROM ddpa_targets ORDER BY created_at"
        )
        return [dict(r) for r in rows]


async def upsert_target(t: dict) -> dict:
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow("SELECT id, name, environment, is_default FROM ddpa_targets WHERE id = $1 FOR UPDATE", t["id"])
            row = await conn.fetchrow(
                """
                INSERT INTO ddpa_targets (id, name, environment, is_default)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (id) DO UPDATE SET
                    name        = EXCLUDED.name,
                    environment = EXCLUDED.environment,
                    is_default  = EXCLUDED.is_default
                RETURNING id, name, environment, is_default, created_at
                """,
                t["id"], t["name"], t.get("environment", "dev"), bool(t.get("isDefault", False)),
            )
            if old is None:
                await audit_service.log(
                    conn=conn, entity_type="target", action="created", entity_id=row["id"], entity_name=row["name"],
                    summary=f"Created target '{row['name']}' ({row['environment']}).", after=dict(row),
                )
            else:
                parts = []
                if old["name"] != row["name"]:
                    parts.append(f"renamed from '{old['name']}'")
                if old["environment"] != row["environment"]:
                    parts.append(f"environment {old['environment']} \u2192 {row['environment']}")
                if old["is_default"] != row["is_default"]:
                    parts.append("set as default" if row["is_default"] else "no longer the default")
                if parts:
                    await audit_service.log(
                        conn=conn, entity_type="target", action="updated", entity_id=row["id"], entity_name=row["name"],
                        summary=f"Updated target '{row['name']}': " + ", ".join(parts) + ".",
                        before=dict(old), after=dict(row),
                    )
            return dict(row)


async def delete_target(target_id: str) -> bool:
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow("SELECT id, name, environment, is_default FROM ddpa_targets WHERE id = $1 FOR UPDATE", target_id)
            result = await conn.execute("DELETE FROM ddpa_targets WHERE id = $1", target_id)
            if result != "DELETE 1" or old is None:
                return False
            await audit_service.log(
                conn=conn, entity_type="target", action="deleted", entity_id=target_id, entity_name=old["name"],
                summary=f"Deleted target '{old['name']}' ({old['environment']}).", before=dict(old),
            )
            return True