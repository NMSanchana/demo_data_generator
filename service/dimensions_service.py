"""CRUD for dimension values and for custom dimensions (the built-in dimensions stay in the frontend seed).

Every change is written to the change history (service/audit_service.py) in the same transaction as the change.
"""
from service import audit_service
from service.postgres_client import get_pool


async def list_dimension_values(dimension_id: str | None = None) -> list[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        if dimension_id:
            rows = await conn.fetch(
                "SELECT * FROM ddpa_dimension_values WHERE dimension_id = $1 ORDER BY name",
                dimension_id
            )
        else:
            rows = await conn.fetch("SELECT * FROM ddpa_dimension_values ORDER BY dimension_id, name")
        return [dict(r) for r in rows]


async def upsert_dimension_value(v: dict) -> dict:
    """Add or rename a value. `v` may carry an optional "context" with readable names."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow("SELECT * FROM ddpa_dimension_values WHERE id = $1 FOR UPDATE", v["id"])
            row = await conn.fetchrow("""
                INSERT INTO ddpa_dimension_values (id, dimension_id, name)
                VALUES ($1, $2, $3)
                ON CONFLICT (id) DO UPDATE SET
                    dimension_id = EXCLUDED.dimension_id,
                    name         = EXCLUDED.name
                RETURNING *
            """,
            v["id"], v["dimensionId"], v["name"],
            )
            if old is None or old["name"] != row["name"] or old["dimension_id"] != row["dimension_id"]:
                names = await audit_service.load_names(conn, v.get("context"))
                dim = names.dimension(row["dimension_id"])
                await audit_service.log(
                    conn=conn, entity_type="dimension_value", action="created" if old is None else "updated",
                    entity_id=row["id"], entity_name=row["name"],
                    summary=(f"Added value '{row['name']}' to dimension '{dim}'." if old is None
                             else f"Renamed value '{old['name']}' to '{row['name']}' in dimension '{dim}'."),
                    before=None if old is None else dict(old), after=dict(row),
                    meta={"dimension_id": row["dimension_id"], "dimension_name": dim},
                )
            return dict(row)


async def delete_dimension_value(value_id: str, context: dict | None = None) -> bool:
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow("SELECT * FROM ddpa_dimension_values WHERE id = $1 FOR UPDATE", value_id)
            result = await conn.execute("DELETE FROM ddpa_dimension_values WHERE id = $1", value_id)
            if result != "DELETE 1" or old is None:
                return False
            names = await audit_service.load_names(conn, context)
            dim = names.dimension(old["dimension_id"])
            await audit_service.log(
                conn=conn, entity_type="dimension_value", action="deleted", entity_id=value_id, entity_name=old["name"],
                summary=f"Removed value '{old['name']}' from dimension '{dim}'.",
                before=dict(old), meta={"dimension_id": old["dimension_id"], "dimension_name": dim},
            )
            return True


async def list_dimensions() -> list[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM ddpa_dimensions ORDER BY precedence DESC, name")
        return [dict(r) for r in rows]


async def upsert_dimension(d: dict) -> dict:
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow("SELECT * FROM ddpa_dimensions WHERE id = $1 FOR UPDATE", d["id"])
            row = await conn.fetchrow("""
                INSERT INTO ddpa_dimensions (id, name, description, precedence)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (id) DO UPDATE SET
                    name        = EXCLUDED.name,
                    description = EXCLUDED.description,
                    precedence  = EXCLUDED.precedence
                RETURNING *
            """,
            d["id"], d["name"], d.get("description") or "", float(d["precedence"]),
            )
            if old is None:
                await audit_service.log(
                    conn=conn, entity_type="dimension", action="created", entity_id=row["id"], entity_name=row["name"],
                    summary=f"Created dimension '{row['name']}'.", after=dict(row),
                )
            else:
                parts = []
                if old["name"] != row["name"]:
                    parts.append(f"renamed from '{old['name']}'")
                if (old["description"] or "") != (row["description"] or ""):
                    parts.append("description changed")
                if old["precedence"] != row["precedence"]:
                    parts.append("priority changed")
                if parts:
                    await audit_service.log(
                        conn=conn, entity_type="dimension", action="updated", entity_id=row["id"], entity_name=row["name"],
                        summary=f"Updated dimension '{row['name']}': " + ", ".join(parts) + ".",
                        before=dict(old), after=dict(row),
                    )
            return dict(row)


async def delete_dimension(dimension_id: str) -> bool:
    """Deletes a custom dimension together with its values and the rules that use it."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow("SELECT * FROM ddpa_dimensions WHERE id = $1 FOR UPDATE", dimension_id)
            n_rules = int((await conn.execute("DELETE FROM ddpa_rules WHERE dimension_id = $1", dimension_id)).split()[-1])
            n_values = int((await conn.execute("DELETE FROM ddpa_dimension_values WHERE dimension_id = $1", dimension_id)).split()[-1])
            result = await conn.execute("DELETE FROM ddpa_dimensions WHERE id = $1", dimension_id)
            if result != "DELETE 1" or old is None:
                return False
            await audit_service.log(
                conn=conn, entity_type="dimension", action="deleted", entity_id=dimension_id, entity_name=old["name"],
                summary=f"Deleted dimension '{old['name']}' with its {n_values} value(s) and {n_rules} rule(s).",
                before=dict(old), meta={"values_removed": n_values, "rules_removed": n_rules},
            )
            return True


async def list_dimension_order() -> list[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id, precedence FROM ddpa_dimension_order")
        return [dict(r) for r in rows]


async def save_dimension_order(items: list[dict], context: dict | None = None) -> list[dict]:
    """Stores the whole priority order in one go. items: [{"id": ..., "precedence": ...}]
    One history entry is written when the order really changed."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            before = {r["id"]: float(r["precedence"]) for r in await conn.fetch("SELECT id, precedence FROM ddpa_dimension_order")}
            for it in items:
                await conn.execute("""
                    INSERT INTO ddpa_dimension_order (id, precedence)
                    VALUES ($1, $2)
                    ON CONFLICT (id) DO UPDATE SET precedence = EXCLUDED.precedence, updated_at = NOW()
                """, it["id"], float(it["precedence"]))
            after = {it["id"]: float(it["precedence"]) for it in items}

            def ranking(d: dict[str, float]) -> list[str]:
                return [k for k, _ in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))]

            changed = [k for k, v in after.items() if before.get(k) != v]
            common = [k for k in after if k in before]
            reordered = ranking({k: after[k] for k in common}) != ranking({k: before[k] for k in common})
            new_ids = [k for k in after if k not in before]
            # Only a real change of the order is history: re-saving the same order (or renumbering it) is not.
            if changed and (reordered or new_ids):
                names = await audit_service.load_names(conn, context)
                order = ranking(after)
                shown = " > ".join(names.dimension(k) for k in order[:8]) + (" > \u2026" if len(order) > 8 else "")
                await audit_service.log(
                    conn=conn, entity_type="dimension_order", action="updated", entity_id="dimension-order",
                    entity_name="Dimension priority order",
                    summary=f"Dimension priority order changed (highest first): {shown}.",
                    before=before or None, after=after, meta={"moved": len(changed), "order": order},
                )
    return await list_dimension_order()