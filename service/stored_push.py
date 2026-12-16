"""Rows of a screen already stored in the profile database (current version), and what has been pushed of them.

A row counts as pushed only when it was saved to THIS target (same profile, APM host, database and login). Everything else is
pending and is pushed as stored; a stored row is regenerated only when its request body cannot be built.

After a push the stored row itself is marked as pushed (its ERP ID, the target it went to, its portable key), so the next
"Push all" skips it and children can link to it. Nothing is ever copied into a second row.
"""
import logging

from service import run_store

logger = logging.getLogger(__name__)


def _same_target(ctx: dict, profile_id: str, context: dict) -> bool:
    return (ctx.get("profile_id") == profile_id
            and str(ctx.get("api_host") or "").lower() == str(context.get("api_host") or "").lower()
            and str(ctx.get("database") or "").lower() == str(context.get("database") or "").lower()
            and ctx.get("identity") == context.get("identity"))


async def screen_rows(profile_id: str, screen_id: str, context: dict) -> dict:
    """-> {"pending": [{"id", "data"}], "pushed": [{"id", "erp_id", "data", "key"}], "total": n}, in stored order."""
    pool = await run_store._profile_pool(profile_id)
    if pool is None:
        return {"pending": [], "pushed": [], "total": 0}
    async with pool.acquire() as conn:
        found = await conn.fetch(
            "SELECT r.id, r.data, r.push_status, r.erp_id, r.push_context, r.replay_manifest FROM dd_rows r "
            "JOIN dd_screen_versions v ON v.id=r.screen_version_id "
            "WHERE UPPER(v.screen_id)=$1 AND v.is_current ORDER BY r.row_index", str(screen_id).upper())
    pending, pushed = [], []
    for r in found:
        data = run_store._as_json(r["data"])
        if not isinstance(data, dict) or not data:
            continue
        ctx = run_store._as_json(r["push_context"]) or {}
        erp_id = run_store._as_json(r["erp_id"])
        if r["push_status"] == "saved" and erp_id is not None and _same_target(ctx, profile_id, context):
            manifest = run_store._as_json(r["replay_manifest"]) or {}
            pushed.append({"id": r["id"], "erp_id": erp_id, "data": data, "key": manifest.get("key")})
        else:
            pending.append({"id": r["id"], "data": data})
    return {"pending": pending, "pushed": pushed, "total": len(pending) + len(pushed)}


async def mark_saved(profile_id: str, row_id: int, erp_id, manifest: dict, context: dict, data: dict | None = None) -> None:
    """The stored row went to the target: remember its ERP ID and portable key. `data` replaces the stored values (a regenerated
    row, or the values the ERP actually holds)."""
    pool = await run_store._profile_pool(profile_id)
    if pool is None:
        raise RuntimeError("Profile database unavailable; the row could not be marked as pushed")
    async with pool.acquire() as conn:
        if data is None:
            done = await conn.execute(
                "UPDATE dd_rows SET push_status='saved', push_message=NULL, push_target=$2, pushed_at=NOW(), "
                "push_context=$3::jsonb, erp_id=$4::jsonb, replay_manifest=$5::jsonb WHERE id=$1",
                row_id, context["database"], context, erp_id, manifest)
        else:
            done = await conn.execute(
                "UPDATE dd_rows SET push_status='saved', push_message=NULL, push_target=$2, pushed_at=NOW(), "
                "push_context=$3::jsonb, erp_id=$4::jsonb, replay_manifest=$5::jsonb, data=$6::jsonb WHERE id=$1",
                row_id, context["database"], context, erp_id, manifest, data)
        if done != "UPDATE 1":
            raise RuntimeError("Could not mark the stored row as pushed")