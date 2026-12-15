"""
Summary tables in the main platform database, filled from the profile databases.

  ddpa_generation_log   one row per generation event (one Generate click) of every profile
  ddpa_profile_stats    one row per profile: screens with data, rows, versions, events, last activity

The rows themselves stay in each profile's own database. These tables exist so the Dashboard can answer "how many
runs / rows" with one or two cheap queries instead of opening every profile database one after another.

Writing is idempotent: an event is identified by (profile_id, run_id), so mirroring it twice only updates it. That is
what makes it safe to call after every save AND to rebuild everything on startup (backfill_summaries), which also
repairs a mirror that failed after a save.
"""

import logging

from service import audit_service, profile_db, profiles_service
from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

MODE_LABELS = {"full": "Full", "partial": "Partial", "add": "Add rows"}


def outcome(ok: int, failed: int) -> str:
    """completed = every screen worked, partial = some failed, failed = none worked, empty = nothing was generated."""
    if failed == 0:
        return "empty" if ok == 0 else "completed"
    return "failed" if ok == 0 else "partial"


# ── reading one profile database ──────────────────────────────────────────────

_EVENTS_SQL = """
SELECT r.id, COALESCE(r.seq_no, r.version_no) AS seq_no, r.mode, r.domain, r.geography,
       r.status AS run_status, r.params->>'connected_job_id' AS connected_job_id,
       r.started_at, r.finished_at, (r.params->>'duration_seconds')::float AS duration_seconds
FROM dd_runs r
WHERE ($1::bigint[] IS NULL OR r.id = ANY($1::bigint[]))
ORDER BY COALESCE(r.seq_no, r.version_no)
"""

_LINKS_SQL = """
SELECT s.run_id, s.screen, s.screen_id, s.message, s.rows_added, s.status AS screen_status,
       COALESCE(s.action, CASE WHEN s.status = 'ok' THEN 'new_version' ELSE 'failed' END) AS action,
       v.version_no
FROM dd_run_screens s LEFT JOIN dd_screen_versions v ON v.id = s.screen_version_id
WHERE s.run_id = ANY($1::bigint[])
ORDER BY s.id
"""


async def _event_summaries(conn, run_ids: list[int] | None) -> list[dict]:
    """Generation events of one profile database (all of them, or only run_ids) with their per-screen outcome."""
    events = await conn.fetch(_EVENTS_SQL, run_ids)
    if not events:
        return []
    links = await conn.fetch(_LINKS_SQL, [e["id"] for e in events])
    by_run: dict[int, list[dict]] = {}
    for s in links:
        by_run.setdefault(s["run_id"], []).append({
            "screen": s["screen"],
            "screen_key": profile_db.screen_key(s["screen_id"], s["screen"]),
            "screen_id": s["screen_id"],
            "action": s["action"],
            "status": s["screen_status"],
            "version_no": s["version_no"],
            "rows_added": int(s["rows_added"] or 0),
            "message": s["message"],
        })
    out: list[dict] = []
    for e in events:
        screens = by_run.get(e["id"], [])
        n_new = sum(1 for x in screens if x["action"] == "new_version")
        n_app = sum(1 for x in screens if x["action"] == "appended")
        n_reused = sum(1 for x in screens if x["action"] == "reused")
        n_failed = sum(1 for x in screens if x["action"] == "failed" or x["status"] == "error")
        out.append({
            **dict(e),
            "screens": screens,
            "screens_total": len(screens),
            "screens_ok": sum(1 for x in screens if x["action"] in ("new_version", "appended") and x["status"] != "error"),
            "screens_failed": n_failed,
            "screens_new_version": n_new,
            "screens_appended": n_app,
            "screens_reused": n_reused,
            "rows_added": sum(x["rows_added"] for x in screens),
            "status": e["run_status"] if e["connected_job_id"] else outcome(n_new + n_app, n_failed),
        })
    return out


def _generation_text(ev: dict, profile_name: str) -> str:
    parts: list[str] = []
    if ev["screens_new_version"]:
        parts.append(f"{ev['screens_new_version']} new version(s)")
    if ev["screens_appended"]:
        parts.append(f"rows added to {ev['screens_appended']} screen(s)")
    if ev["screens_failed"]:
        parts.append(f"{ev['screens_failed']} failed")
    detail = ", ".join(parts) if parts else "nothing stored"
    mode = MODE_LABELS.get(ev.get("mode") or "", "Generate")
    return f"{mode} run #{ev['seq_no']} on '{profile_name}': {detail} (+{ev['rows_added']} rows)."


_UPSERT_EVENT_SQL = """
INSERT INTO ddpa_generation_log (
    profile_id, profile_name, run_id, seq_no, mode, status, screens_total, screens_ok, screens_failed,
    screens_new_version, screens_appended, screens_reused, rows_added, duration_seconds, domain,
    geography, started_at, finished_at, summary)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19::jsonb)
ON CONFLICT (profile_id, run_id) DO UPDATE SET
    profile_name = EXCLUDED.profile_name, seq_no = EXCLUDED.seq_no, mode = EXCLUDED.mode, status = EXCLUDED.status,
    screens_total = EXCLUDED.screens_total, screens_ok = EXCLUDED.screens_ok, screens_failed = EXCLUDED.screens_failed,
    screens_new_version = EXCLUDED.screens_new_version, screens_appended = EXCLUDED.screens_appended,
    screens_reused = EXCLUDED.screens_reused, rows_added = EXCLUDED.rows_added,
    duration_seconds = EXCLUDED.duration_seconds, domain = EXCLUDED.domain,
    geography = EXCLUDED.geography, started_at = EXCLUDED.started_at, finished_at = EXCLUDED.finished_at,
    summary = EXCLUDED.summary
RETURNING (xmax = 0) AS inserted
"""

_UPSERT_STATS_SQL = """
INSERT INTO ddpa_profile_stats (profile_id, screens_with_data, total_rows, rows_all_versions, total_screen_versions,
                                generation_events, last_generated_at, last_status, updated_at)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8, NOW())
ON CONFLICT (profile_id) DO UPDATE SET
    screens_with_data = EXCLUDED.screens_with_data, total_rows = EXCLUDED.total_rows,
    rows_all_versions = EXCLUDED.rows_all_versions, total_screen_versions = EXCLUDED.total_screen_versions,
    generation_events = EXCLUDED.generation_events, last_generated_at = EXCLUDED.last_generated_at,
    last_status = EXCLUDED.last_status, updated_at = NOW()
"""


async def sync_profile(profile_id: str, run_ids: list[int] | None = None, audit_new: bool = False) -> dict | None:
    """Copy a profile's generation events (all, or only run_ids) and its summary numbers into the main database.

    audit_new=True also writes a 'generated' entry to the change history for every event that is new here; the live
    save path uses it. The startup backfill does not (old history is not invented).

    The events and the stats are written in ONE main-database transaction. Returns None when the profile or its
    database is not available, else {"events": n, "stats": {...}}. Raises on a database error: callers decide."""
    profile = await profiles_service.get_profile(profile_id)
    if not profile or profile.get("db_status") != "ready":
        return None
    name = profile.get("name") or profile_id
    pool = await profile_db.get_profile_pool(profile.get("db_name") or profile_db.db_name_for(profile_id))

    async with pool.acquire() as conn:
        events = await _event_summaries(conn, run_ids)
        if run_ids is None:
            latest = events[-1:]
        else:  # the status shown for the profile is always the newest event's, whichever events are mirrored now
            latest_id = await conn.fetchval("SELECT id FROM dd_runs ORDER BY COALESCE(seq_no, version_no) DESC LIMIT 1")
            latest = await _event_summaries(conn, [latest_id]) if latest_id is not None else []
        counts = await conn.fetchrow(
            """
            SELECT COUNT(*) FILTER (WHERE is_current AND row_count > 0)       AS screens_with_data,
                   COALESCE(SUM(row_count) FILTER (WHERE is_current), 0)      AS total_rows,
                   COALESCE(SUM(row_count), 0)                                AS rows_all_versions,
                   COUNT(*)                                                   AS total_screen_versions
            FROM dd_screen_versions
            """
        )
        n_events = int(await conn.fetchval("SELECT COUNT(*) FROM dd_runs") or 0)
        last_at = await conn.fetchval("SELECT MAX(COALESCE(finished_at, started_at)) FROM dd_runs")

    last = latest[-1] if latest else None
    stats = {
        "screens_with_data": int(counts["screens_with_data"] or 0),
        "total_rows": int(counts["total_rows"] or 0),
        "rows_all_versions": int(counts["rows_all_versions"] or 0),
        "total_screen_versions": int(counts["total_screen_versions"] or 0),
        "generation_events": n_events,
        "last_generated_at": last_at,
        "last_status": last["status"] if last else None,
    }

    async with get_pool().acquire() as main:
        async with main.transaction():
            for ev in events:
                inserted = await main.fetchval(
                    _UPSERT_EVENT_SQL,
                    profile_id, name, ev["id"], ev["seq_no"], ev["mode"], ev["status"], ev["screens_total"], ev["screens_ok"],
                    ev["screens_failed"], ev["screens_new_version"], ev["screens_appended"], ev["screens_reused"],
                    ev["rows_added"], ev["duration_seconds"], ev["domain"], ev["geography"],
                    ev["started_at"], ev["finished_at"], ev["screens"],
                )
                if inserted and audit_new:
                    await audit_service.log(
                        conn=main, entity_type="generation", action="generated", profile_id=profile_id,
                        entity_id=str(ev["id"]), entity_name=name, summary=_generation_text(ev, name),
                        meta={
                            "seq_no": ev["seq_no"], "mode": ev["mode"], "status": ev["status"],
                            "rows_added": ev["rows_added"], "screens": ev["screens"],
                            "duration_seconds": ev["duration_seconds"],
                        },
                    )
            await main.execute(
                _UPSERT_STATS_SQL, profile_id, stats["screens_with_data"], stats["total_rows"], stats["rows_all_versions"],
                stats["total_screen_versions"], stats["generation_events"], stats["last_generated_at"], stats["last_status"],
            )
            if events and last is not None:
                # the profile row keeps pointing at the latest generation (kept for older clients)
                await main.execute("UPDATE ddpa_profiles SET current_version = $2 WHERE id = $1", profile_id, last["seq_no"])
    return {"events": len(events), "stats": stats}


async def backfill_summaries() -> None:
    """On startup: fill the summary tables from the profile databases for every profile whose copy is missing or
    out of date. Idempotent and best effort: one unreadable profile never stops the others."""
    try:
        profiles = await profiles_service.list_profiles()
    except Exception:  # noqa: BLE001
        logger.exception("stats: could not list the profiles for the summary backfill")
        return
    done = skipped = 0
    for p in profiles:
        if p.get("db_status") != "ready":
            continue
        pid = p["id"]
        try:
            pool = await profile_db.get_profile_pool(p.get("db_name") or profile_db.db_name_for(pid))
            async with pool.acquire() as conn:
                in_profile = int(await conn.fetchval("SELECT COUNT(*) FROM dd_runs") or 0)
            async with get_pool().acquire() as main:
                logged = int(await main.fetchval("SELECT COUNT(*) FROM ddpa_generation_log WHERE profile_id = $1", pid) or 0)
                has_stats = bool(await main.fetchval("SELECT 1 FROM ddpa_profile_stats WHERE profile_id = $1", pid))
            if has_stats and logged == in_profile:
                skipped += 1
                continue
            await sync_profile(pid)
            done += 1
        except Exception:  # noqa: BLE001
            logger.exception("stats: could not fill the summary of profile %s", pid)
    logger.info("stats: summary backfill finished (%d profile(s) filled, %d already up to date)", done, skipped)
