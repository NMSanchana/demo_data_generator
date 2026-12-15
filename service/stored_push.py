"""Rows of a screen already stored in the profile database (current version) that still have to be pushed to the connected target.

A row counts as pushed only when it was saved to THIS target (same profile, APM host, database and login). Everything else is
pending and is pushed as stored; nothing is regenerated unless the stored rows are rejected when the request body is built.
"""
import logging

from service import run_store

logger = logging.getLogger(__name__)


async def pending_rows(profile_id: str, screen_id: str, context: dict) -> dict:
    """-> {"rows": [row dicts still to push], "total": n stored rows, "pushed": n already saved in this target}."""
    pool = await run_store._profile_pool(profile_id)
    if pool is None:
        return {"rows": [], "total": 0, "pushed": 0}
    async with pool.acquire() as conn:
        found = await conn.fetch(
            "SELECT r.data, r.push_status, r.erp_id, r.push_context FROM dd_rows r "
            "JOIN dd_screen_versions v ON v.id=r.screen_version_id "
            "WHERE UPPER(v.screen_id)=$1 AND v.is_current ORDER BY r.row_index", str(screen_id).upper())
    rows, pushed = [], 0
    for r in found:
        ctx = run_store._as_json(r["push_context"]) or {}
        saved_here = (r["push_status"] == "saved" and r["erp_id"] is not None
                      and ctx.get("profile_id") == profile_id
                      and str(ctx.get("api_host") or "").lower() == str(context.get("api_host") or "").lower()
                      and str(ctx.get("database") or "").lower() == str(context.get("database") or "").lower()
                      and ctx.get("identity") == context.get("identity"))
        if saved_here:
            pushed += 1
        else:
            data = run_store._as_json(r["data"])
            if isinstance(data, dict) and data:
                rows.append(data)
    return {"rows": rows, "total": len(found), "pushed": pushed}