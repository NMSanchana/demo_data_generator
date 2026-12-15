"""
Stores generated data in the profile's own database (service/profile_db.py), with versions PER SCREEN.

The model
  - Every screen of a profile has its own versions: v1, v2, v3 ... Exactly one is the screen's CURRENT version.
  - The profile's current data = the current version of every screen. A screen generated in an earlier run is never
    lost when a later run only generates other screens.
  - "New version" (mode full / partial): each generated screen gets the next version number of THAT screen, which
    becomes its current version. The older versions stay.
  - "Add rows" (mode add): the new rows are appended to the screen's current version. No new version number; the
    version's row count goes up. A screen with no data yet gets v1.
  - One click on Generate is one generation event (a row in dd_runs, numbered #1, #2 ... per profile). For each screen
    the event records what it did (dd_run_screens.action): new_version | appended | failed | reused.
  - Parents that were only reused are not copied; the event just points at their current version.
  - dd_rows.run_id is the event that ADDED the row, so "new in the last add" can be shown.

Storing is best effort: generation must never fail because storage did. save_run() never raises; it returns a small
dict describing what happened, which /generate passes back to the UI.

After the profile database is written, the event and the profile's summary numbers are mirrored into the main
database (ddpa_generation_log, ddpa_profile_stats) together with a change-history entry (service/stats_service.py).
The two databases cannot share a transaction; if the mirror fails the data is safe and the next startup repairs it.
"""

import json
import logging
import hashlib
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import asyncpg

from service import audit_service, profile_db, profiles_service, stats_service
from service.postgres_client import get_pool
from service.profile_db import screen_key

logger = logging.getLogger(__name__)

_ADVISORY_LOCK_KEY = 7_411_001  # serialises version numbering and appending within one profile database

DEFAULT_ROW_SAMPLE = 30
MAX_IDENTIFIER_VALUES = 100_000


def _as_json(v):
    return json.loads(v) if isinstance(v, (str, bytes)) else v


def _key_of(r) -> str:
    return screen_key(r.screen_id, r.screen)


# ══ writing ═══════════════════════════════════════════════════════════════════

_LINK_SQL = """
INSERT INTO dd_run_screens (run_id, feature_id, feature_name, data_template, screen, screen_id, module, kms_module,
                            resolved_via, fields_source, fields, status, message, apm_ready, row_count,
                            screen_version_id, action, rows_added)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12,$13,$14,$15,$16,$17,$18)
RETURNING id
"""


async def _link(conn: asyncpg.Connection, run_id: int, r, screen_version_id: int | None, action: str,
                status: str, message: str | None, rows_added: int) -> int:
    """Record what the event did to one screen."""
    return await conn.fetchval(
        _LINK_SQL,
        run_id, r.feature_id, r.feature_name, r.data_template, r.screen, r.screen_id, r.module, r.kms_module,
        r.resolved_via, r.fields_source, r.fields or [], status, message, bool(r.apm_ready), rows_added,
        screen_version_id, action, rows_added,
    )


async def _insert_rows(conn: asyncpg.Connection, run_screen_id: int, run_id: int, screen: str,
                       screen_version_id: int, start_index: int, rows: list[dict], manifests=None,
                       confirmations=None, context=None) -> None:
    if manifests and len(manifests) != len(rows):
        raise ValueError("Portable row references do not match the stored rows")
    await conn.executemany(
        "INSERT INTO dd_rows (run_screen_id, run_id, screen, row_index, data, screen_version_id, replay_manifest, "
        "erp_id, push_status, push_context, push_target, pushed_at) "
        "VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8::jsonb, $9, $10::jsonb, $11, "
        "CASE WHEN $9::text='saved' THEN NOW() ELSE NULL END)",
        [(run_screen_id, run_id, screen, start_index + i, row, screen_version_id,
          manifests[i] if manifests else None,
          confirmations[i]["erp_id"] if confirmations else None,
          "saved" if confirmations else None, context if confirmations else None,
          context["database"] if confirmations else None) for i, row in enumerate(rows)],
    )


async def _save(conn: asyncpg.Connection, meta: dict, results: list) -> dict:
    mode = meta.get("mode") or ("add" if meta.get("top_up") else "partial")
    add_mode = mode == "add"

    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)

        checkpoint = meta.get("checkpoint_run_id")
        if checkpoint:
            prior = await conn.fetchrow("SELECT seq_no, params FROM dd_runs WHERE id = $1", checkpoint)
            if not prior or (_as_json(prior["params"]) or {}).get("connected_job_id") != meta.get("connected_job_id"):
                raise ValueError("Checkpoint does not belong to this connected job")
            seq_no, run_id = prior["seq_no"], checkpoint
        else:
            seq_no = await conn.fetchval(
            "SELECT GREATEST(COALESCE(MAX(seq_no), 0), COALESCE(MAX(version_no), 0)) + 1 FROM dd_runs"
            )
            run_id = await conn.fetchval(
            """
            INSERT INTO dd_runs (version_no, seq_no, status, is_current, top_up, domain, subdomain, geography,
                                 resolved_geography, mode, seed,
                                 row_count_requested, params, finished_at)
            VALUES ($1, $1, 'completed', FALSE, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, NOW())
            RETURNING id
            """,
            seq_no, add_mode, meta.get("domain"), meta.get("subdomain"), meta.get("geography"),
            meta.get("resolved_geography"), mode, meta.get("seed"),
            meta.get("row_count"),
            {
                "connected_job_id": meta.get("connected_job_id"),
                "target_context": meta.get("target_context"),
                "dependency_plan": meta.get("dependency_plan"),
                "replay_run_id": meta.get("replay_run_id"),
                "features": [r.feature_id for r in results if r.feature_id],
                # Real wall-clock time of the request. started_at/finished_at cannot show this: both come from
                # NOW(), which Postgres freezes at the start of the transaction.
                "duration_seconds": meta.get("duration_seconds"),
                "logs": meta.get("logs") or [],
                "tokens": meta.get("tokens"),
            },
        )

        touched: dict[str, dict] = {}   # screen key -> the version this event created or added to
        outcomes: list[dict] = []
        rows_saved = 0

        for r in results:
            key = _key_of(r)
            rows = r.rows or []
            confirmations = getattr(r, "push_results", []) if meta.get("erp_first") else None
            if meta.get("erp_first") and rows and not r.reused:
                if (len(confirmations) != len(rows) or any(
                        p.get("status") != "saved" or p.get("erp_id") in (None, "")
                        or isinstance(p.get("erp_id"), bool) for p in confirmations)):
                    raise ValueError("Only ERP-confirmed rows can enter this profile dataset")
            base = {"screen": r.screen, "screen_key": key, "screen_id": r.screen_id}

            # 1. a parent that was only reused: point at its current version, copy nothing
            if r.reused:
                cur = await conn.fetchrow(
                    "SELECT id, version_no, row_count FROM dd_screen_versions WHERE screen_key = $1 AND is_current", key
                )
                if cur is None:
                    logger.warning("run_store: reused screen %s has no stored version; not recorded", r.screen)
                    continue
                link_id = await _link(conn, run_id, r, cur["id"], "reused", "ok", r.message, 0)
                if meta.get("erp_first"):
                    ids = [p["row_id"] for p in r.push_results]
                    await conn.execute("UPDATE dd_run_screens SET reused_row_ids=$2::jsonb WHERE id=$1", link_id, ids)
                outcomes.append({**base, "action": "reused", "version_no": cur["version_no"], "rows_added": 0,
                                 "total_rows": cur["row_count"], "message": r.message})
                continue

            # 2. a screen that failed, or produced nothing: recorded, but no version is created and the last good
            #    version (if any) stays current
            if r.status != "ok" or not rows:
                message = r.message if r.status != "ok" else "No rows were produced, so nothing was stored for this screen."
                updated = "UPDATE 0"
                if meta.get("erp_first"):
                    updated = await conn.execute(
                        "UPDATE dd_run_screens SET status='error', message=$3 WHERE run_id=$1 AND screen_id=$2",
                        run_id, r.screen_id, message)
                if updated == "UPDATE 0":
                    await _link(conn, run_id, r, None, "failed", "error", message, 0)
                outcomes.append({**base, "action": "failed", "version_no": None, "rows_added": 0,
                                 "total_rows": None, "message": message})
                continue

            # 3. generated rows: append to the current version ("add rows"), or create the next version
            target = touched.get(key)           # the same screen twice in one event: the second one adds to the first
            if target is None and meta.get("erp_first"):
                cur = await conn.fetchrow(
                    "SELECT v.id, v.version_no FROM dd_screen_versions v JOIN dd_run_screens s ON s.screen_version_id=v.id "
                    "WHERE v.screen_key=$1 AND s.run_id=$2 AND s.action<>'reused' ORDER BY s.id DESC LIMIT 1", key, run_id)
                if cur:
                    target = dict(cur)
            if target is None and add_mode:
                cur = await conn.fetchrow(
                    "SELECT id, version_no FROM dd_screen_versions WHERE screen_key = $1 AND is_current", key
                )
                if cur is not None:
                    target = {"id": cur["id"], "version_no": cur["version_no"]}

            if target is not None:
                sv_id, version_no = target["id"], target["version_no"]
                start_index = (await conn.fetchval(
                    "SELECT COALESCE(MAX(row_index), -1) + 1 FROM dd_rows WHERE screen_version_id = $1", sv_id
                )) or 0
                prior_link = None
                if meta.get("erp_first"):
                    prior_link = await conn.fetchrow(
                        "SELECT id, action FROM dd_run_screens WHERE run_id=$1 AND screen_version_id=$2 "
                        "AND action<>'reused' ORDER BY id DESC LIMIT 1", run_id, sv_id)
                if prior_link:
                    run_screen_id = prior_link["id"]
                    await conn.execute(
                        "UPDATE dd_run_screens SET row_count=row_count+$2, rows_added=rows_added+$2 WHERE id=$1",
                        run_screen_id, len(rows))
                else:
                    run_screen_id = await _link(conn, run_id, r, sv_id, "appended", "ok", r.message, len(rows))
                total_rows = await conn.fetchval(
                    "UPDATE dd_screen_versions SET row_count = row_count + $2, fields = $3::jsonb, apm_ready = $4, "
                    "updated_at = NOW() WHERE id = $1 RETURNING row_count",
                    sv_id, len(rows), r.fields or [], bool(r.apm_ready),
                )
                action = prior_link["action"] if prior_link else "appended"
            else:
                version_no = await conn.fetchval(
                    "SELECT COALESCE(MAX(version_no), 0) + 1 FROM dd_screen_versions WHERE screen_key = $1", key
                )
                await conn.execute(
                    "UPDATE dd_screen_versions SET is_current = FALSE WHERE screen_key = $1 AND is_current", key
                )
                sv_id = await conn.fetchval(
                    """
                    INSERT INTO dd_screen_versions (screen_key, screen, screen_id, feature_id, feature_name, module,
                                                    kms_module, data_template, resolved_via, fields_source, fields,
                                                    apm_ready, version_no, is_current, row_count, status, created_run_id)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12,$13,TRUE,$14,'ok',$15)
                    RETURNING id
                    """,
                    key, r.screen, r.screen_id, r.feature_id, r.feature_name, r.module, r.kms_module, r.data_template,
                    r.resolved_via, r.fields_source, r.fields or [], bool(r.apm_ready), version_no, len(rows), run_id,
                )
                run_screen_id = await _link(conn, run_id, r, sv_id, "new_version", "ok", r.message, len(rows))
                start_index, total_rows, action = 0, len(rows), "new_version"
                target = {"id": sv_id, "version_no": version_no}

            await _insert_rows(conn, run_screen_id, run_id, r.screen, sv_id, start_index, rows,
                               getattr(r, "row_manifest", None), confirmations, meta.get("target_context"))
            if meta.get("erp_first"):
                # Same transaction as the confirmed row: a crash cannot clear the
                # uncertain-write guard without storing the accepted ERP data.
                await conn.execute("UPDATE dd_runs SET params=params - 'pending_write' WHERE id=$1", run_id)
            rows_saved += len(rows)
            touched[key] = target
            outcomes.append({**base, "action": action, "version_no": version_no, "rows_added": len(rows),
                             "total_rows": total_rows, "message": r.message})

        n_ok = sum(1 for o in outcomes if o["action"] in ("new_version", "appended"))
        n_failed = sum(1 for o in outcomes if o["action"] == "failed")
        status = stats_service.outcome(n_ok, n_failed)
        if meta.get("connected_job_id"):
            status = "running"
            await conn.execute("UPDATE dd_runs SET finished_at = NULL WHERE id = $1", run_id)
        await conn.execute("UPDATE dd_runs SET status = $2 WHERE id = $1", run_id, status)

    return {
        "run_id": run_id,
        "seq_no": seq_no,
        "version_no": seq_no,   # older clients show this as "Stored as vN": it is the generation number now
        "status": status,
        "mode": mode,
        "appended": any(o["action"] == "appended" for o in outcomes),
        "rows_saved": rows_saved,
        "screens": outcomes,
    }


async def save_run(profile_id: str, meta: dict, results: list) -> dict:
    """Persist one /generate outcome. Never raises. Returns
    {"saved", "seq_no", "version_no", "run_id", "status", "mode", "appended", "rows_saved", "screens", "db_name", "error"}
    where "screens" lists, per screen, {screen, screen_key, screen_id, action, version_no, rows_added, total_rows, message}."""
    info: dict = {
        "saved": False, "seq_no": None, "version_no": None, "run_id": None, "appended": False,
        "rows_saved": 0, "screens": [], "db_name": None, "error": None,
    }
    try:
        profile = await profiles_service.get_profile(profile_id)
        if profile is None:
            info["error"] = "This profile is not saved in the backend yet, so nothing was stored. Save the profile first."
            return info

        if profile.get("db_status") != "ready":
            ensured = await profile_db.ensure_profile_db(profile_id)
            if ensured["db_status"] != "ready":
                info["error"] = f"The profile database is not ready: {ensured.get('db_error')}"
                return info
            profile = await profiles_service.get_profile(profile_id) or profile

        db_name = profile.get("db_name") or profile_db.db_name_for(profile_id)
        info["db_name"] = db_name

        for attempt in (1, 2):
            try:
                pool = await profile_db.get_profile_pool(db_name)
                async with pool.acquire() as conn:
                    saved = await _save(conn, meta, results)
                break
            except asyncpg.InvalidCatalogNameError:
                # the database was removed behind our back: rebuild it once, then retry
                await profile_db.close_profile_pool(db_name)
                if attempt == 2:
                    raise
                await profile_db.ensure_profile_db(profile_id)

        info.update(saved)
        info["saved"] = True
        logger.info("run_store: profile %s -> generation #%s (%s row(s), mode=%s) in %s",
                    profile_id, saved["seq_no"], saved["rows_saved"], saved["mode"], db_name)
    except Exception as e:  # noqa: BLE001
        logger.exception("run_store: could not store the run for profile %s", profile_id)
        info["error"] = f"{type(e).__name__}: {e}"[:400]
        return info

    # The data is safe. Mirror the event and the profile's numbers into the main database (best effort).
    try:
        await stats_service.sync_profile(profile_id, [info["run_id"]], audit_new=True)
    except Exception:  # noqa: BLE001
        logger.exception("run_store: stored generation #%s of profile %s but could not mirror it into the main "
                         "database; the next startup repairs it", info.get("seq_no"), profile_id)
    return info


# ══ reading: parent reuse (shapes unchanged, now per screen) ══════════════════

async def _profile_pool(profile_id: str):
    profile = await profiles_service.get_profile(profile_id)
    if not profile or profile.get("db_status") != "ready":
        return None
    return await profile_db.get_profile_pool(profile.get("db_name") or profile_db.db_name_for(profile_id))


async def is_connected_row(profile_id: str, row_id=None, screen_id=None, screen=None, row=None) -> bool:
    """Keep connected checkpoints out of the legacy fuzzy/manual save path."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        raise RuntimeError("Cannot check row provenance: profile database unavailable")
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM dd_rows r JOIN dd_runs g ON g.id=r.run_id "
            "JOIN dd_run_screens s ON s.id=r.run_screen_id "
            "WHERE g.params->>'connected_job_id' IS NOT NULL AND "
            "(($1::bigint IS NOT NULL AND r.id=$1) OR ($1::bigint IS NULL AND "
            "(s.screen_id=$2 OR s.screen=$3) AND r.data=$4::jsonb)))",
            row_id, screen_id, screen, row))


async def connected_rows(profile_id: str, run_id: int, screen_id: str) -> list[dict]:
    pool = await _profile_pool(profile_id)
    if pool is None:
        raise RuntimeError("Profile database unavailable")
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT r.id, r.data FROM dd_rows r JOIN dd_run_screens s ON s.id=r.run_screen_id "
            "WHERE r.run_id=$1 AND s.screen_id=$2 ORDER BY r.row_index", run_id, screen_id)
    return [{"id": row["id"], "data": row["data"]} for row in rows]


@asynccontextmanager
async def connected_profile_lock(profile_id: str):
    """Serialize a profile's ERP writes across workers, not just local commits."""
    key = int.from_bytes(hashlib.sha256(("erp:" + profile_id).encode()).digest()[:8], "big", signed=True)
    async with get_pool().acquire() as conn:
        acquired = await conn.fetchval("SELECT pg_try_advisory_lock($1)", key)
        if not acquired:
            raise ValueError("This profile already has a connected generation in progress")
        try:
            yield
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", key)


async def assert_no_uncertain_write(profile_id: str):
    pool = await _profile_pool(profile_id)
    if pool is None:
        return
    async with pool.acquire() as conn:
        run = await conn.fetchval("SELECT id FROM dd_runs WHERE params ? 'pending_write' ORDER BY id DESC LIMIT 1")
    if run:
        raise ValueError(f"Run {run} has an unconfirmed ERP write. Reconcile it before generating again; do not blindly retry.")


async def write_intent(profile_id: str, run_id: int, screen_id: str, row_key: str, erp_id=None):
    """Recovery metadata only, NOT generated row data or an API response."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        raise RuntimeError("Profile database unavailable; ERP save was not attempted")
    async with pool.acquire() as conn:
        result = await conn.execute("UPDATE dd_runs SET params=params || $2::jsonb WHERE id=$1",
                                    run_id, {"pending_write": {"screen_id": screen_id, "key": row_key, "erp_id": erp_id}})
        if result != "UPDATE 1":
            raise RuntimeError("Cannot record ERP write intent")


async def confirmed_screen_rows(profile_id: str, screen_id: str, context: dict) -> list[dict]:
    """Only immutable, confirmed rows from the same profile/target/permission scope."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT r.id, r.data, r.erp_id, r.replay_manifest, v.version_no FROM dd_rows r "
            "JOIN dd_screen_versions v ON v.id=r.screen_version_id "
            "WHERE UPPER(v.screen_id)=$1 AND v.is_current AND r.push_status='saved' "
            "AND r.erp_id IS NOT NULL AND NOT r.edited "
            "AND r.push_context->>'profile_id'=$2 "
            "AND lower(r.push_context->>'api_host')=lower($3) "
            "AND lower(r.push_context->>'database')=lower($4) "
            "AND r.push_context->>'identity'=$5 ORDER BY r.row_index",
            screen_id.upper(), profile_id, context["api_host"], context["database"], context["identity"])
    return [dict(r) for r in rows if r["replay_manifest"] and r["replay_manifest"].get("key")]


async def replay_dataset(profile_id: str, run_id: int) -> dict:
    """Read an exact, completed snapshot; legacy rows cannot safely infer parent links."""
    bundle = await get_bundle(profile_id, run_id)
    if not bundle or bundle.get("run_status") != "completed" or not bundle.get("dependency_plan"):
        raise ValueError("Choose a completed dependency-first run with portable parent references")
    screens = {s["screen_id"]: s for s in bundle["screens"] if s.get("rows")}
    order = bundle["dependency_plan"]["order"]
    if set(screens) != set(order):
        raise ValueError("Stored run is incomplete; one or more dependency screens are missing")
    seen = set()
    for sid in order:
        screen = screens[sid]
        manifests = screen.get("row_manifest") or []
        if len(manifests) != len(screen["rows"]):
            raise ValueError(f"{screen['screen']}: stored parent references are missing")
        for manifest in manifests:
            if not manifest or not manifest.get("key") or (sid, manifest["key"]) in seen:
                raise ValueError("Stored row keys are missing or duplicated")
            bindings = bundle["dependency_plan"]["screens"][sid]["bindings"]
            if set(manifest.get("links", {})) != set(bindings):
                raise ValueError("Stored row relationships do not match the dependency plan")
            external = bundle["dependency_plan"]["screens"][sid].get("external", {})
            if set(manifest.get("external", {})) != set(external):
                raise ValueError("Stored ERP lookup references do not match the dependency plan")
            for linked, ref in manifest.get("external", {}).items():
                if ref.get("field") != external[linked]["key_field"] or ref.get("value") in (None, ""):
                    raise ValueError("Stored ERP lookup reference has no portable business key")
            for linked, ref in manifest.get("links", {}).items():
                if ref.get("screen_id") != bindings[linked]["screen_id"]:
                    raise ValueError("Stored row points to the wrong parent screen")
                if (ref.get("screen_id"), ref.get("key")) not in seen:
                    raise ValueError("Stored dependency is missing or is not before its child")
            seen.add((sid, manifest["key"]))
    return {"plan": bundle["dependency_plan"], "screens": screens}


async def connected_push_state(profile_id: str, row_id: int, status: str, context: dict, message=None):
    """Durable progress only. Pending means reconcile against ERP before any retry."""
    if status not in {"pending", "saved", "failed", "unknown"}:
        raise ValueError("Invalid connected push status")
    pool = await _profile_pool(profile_id)
    if pool is None:
        raise RuntimeError("Profile database unavailable; push was stopped")
    async with pool.acquire() as conn:
        updated = await conn.execute(
            "UPDATE dd_rows SET push_status=$2, push_message=$3, push_target=$4, "
            "push_context=$5::jsonb, pushed_at=NOW() WHERE id=$1",
            row_id, status, str(message)[:1000] if message else None, context["database"], context)
        if updated != "UPDATE 1":
            raise RuntimeError("Could not checkpoint the row; push was stopped")


async def finish_connected_run(profile_id: str, run_id: int, status: str, logs: list):
    pool = await _profile_pool(profile_id)
    if pool is None:
        raise RuntimeError("Profile database unavailable")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE dd_runs SET status=$2, finished_at=NOW(), params=params || $3::jsonb WHERE id=$1",
            run_id, status, {"logs": logs})
    await stats_service.sync_profile(profile_id, [run_id], audit_new=False)


async def stored_screen_info(profile_id: str) -> dict[str, dict]:
    """{SCREEN_ID (upper-case): {"version_no", "row_count"}} for every screen that has rows in its CURRENT version.
    Used by relationship-based generation to reuse parent data instead of generating it again, and by the
    "Checks before you generate" list to say how many rows will be reused. Never raises."""
    try:
        pool = await _profile_pool(profile_id)
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            found = await conn.fetch(
                "SELECT UPPER(screen_id) AS sid, version_no, row_count FROM dd_screen_versions "
                "WHERE is_current AND row_count > 0 AND screen_id IS NOT NULL"
            )
        return {r["sid"]: {"version_no": r["version_no"], "row_count": int(r["row_count"] or 0)} for r in found}
    except Exception:  # noqa: BLE001
        logger.exception("run_store: could not read stored screens for profile %s", profile_id)
        return {}


async def stored_screen_versions(profile_id: str) -> dict[str, int]:
    """{SCREEN_ID (upper-case): version_no} -- the version part of stored_screen_info(). Never raises."""
    return {sid: info["version_no"] for sid, info in (await stored_screen_info(profile_id)).items()}


async def stored_screen_data(profile_id: str, screen_ids: list[str], max_rows: int = 200) -> dict[str, dict]:
    """{SCREEN_ID (upper-case): {"name", "fields", "rows", "version_no", plus the screen's stored details}} from the
    CURRENT version of each given screen (at most max_rows rows each). Never raises."""
    out: dict[str, dict] = {}
    ids = sorted({str(i).upper() for i in screen_ids if i})
    if not ids:
        return out
    try:
        pool = await _profile_pool(profile_id)
        if pool is None:
            return out
        async with pool.acquire() as conn:
            screens = await conn.fetch(
                """
                SELECT id, UPPER(screen_id) AS sid, screen_id, screen, fields, feature_id, feature_name, data_template,
                       module, kms_module, resolved_via, fields_source, apm_ready, version_no
                FROM dd_screen_versions
                WHERE is_current AND row_count > 0 AND UPPER(screen_id) = ANY($1::text[])
                """,
                ids,
            )
            for s in screens:
                rows = await conn.fetch(
                    "SELECT data FROM dd_rows WHERE screen_version_id = $1 ORDER BY row_index LIMIT $2", s["id"], max_rows
                )
                out[s["sid"]] = {
                    "name": s["screen"],
                    "fields": _as_json(s["fields"]) or [],
                    "rows": [_as_json(r["data"]) for r in rows],
                    "version_no": s["version_no"],
                    "screen_id": s["screen_id"], "feature_id": s["feature_id"], "feature_name": s["feature_name"],
                    "data_template": s["data_template"], "module": s["module"], "kms_module": s["kms_module"],
                    "resolved_via": s["resolved_via"], "fields_source": s["fields_source"], "apm_ready": bool(s["apm_ready"]),
                }
    except Exception:  # noqa: BLE001
        logger.exception("run_store: could not read stored rows for profile %s", profile_id)
    return out


# ══ reading: screens, versions and rows ═══════════════════════════════════════

async def _find_key(conn: asyncpg.Connection, screen: str) -> str | None:
    """Accepts a screen key, a KMS screen id or a display name; returns the screen key, or None."""
    wanted = str(screen or "").strip().upper()
    if not wanted:
        return None
    key = await conn.fetchval("SELECT screen_key FROM dd_screen_versions WHERE screen_key = $1 LIMIT 1", wanted)
    if key:
        return key
    return await conn.fetchval(
        "SELECT screen_key FROM dd_screen_versions WHERE UPPER(screen) = $1 ORDER BY is_current DESC, version_no DESC LIMIT 1",
        wanted,
    )


async def get_screen_current_state(profile_id: str, screens: list[str]) -> dict[str, dict]:
    """What each screen has right now, for the Generator's "what will happen" preview.
    `screens`: screen keys, KMS screen ids or screen names. Returns {requested value (upper case): {...}} for the ones
    that have a current version: {"screen_version_id", "screen_key", "screen", "version_no", "row_count",
    "next_version_no"}. A screen that is not in the result has no data yet. Never raises."""
    out: dict[str, dict] = {}
    wanted = sorted({str(s).strip().upper() for s in screens if s and str(s).strip()})
    if not wanted:
        return out
    try:
        pool = await _profile_pool(profile_id)
        if pool is None:
            return out
        async with pool.acquire() as conn:
            found = await conn.fetch(
                """
                SELECT v.id, v.screen_key, v.screen, v.version_no, v.row_count,
                       (SELECT MAX(x.version_no) + 1 FROM dd_screen_versions x WHERE x.screen_key = v.screen_key) AS next_version_no
                FROM dd_screen_versions v
                WHERE v.is_current AND (v.screen_key = ANY($1::text[]) OR UPPER(v.screen) = ANY($1::text[]))
                """,
                wanted,
            )
        for v in found:
            state = {
                "screen_version_id": v["id"], "screen_key": v["screen_key"], "screen": v["screen"],
                "version_no": v["version_no"], "row_count": int(v["row_count"] or 0),
                "next_version_no": v["next_version_no"],
            }
            for k in (v["screen_key"], str(v["screen"]).upper()):
                if k in wanted and k not in out:
                    out[k] = state
    except Exception:  # noqa: BLE001
        logger.exception("run_store: could not read the current state of the screens of profile %s", profile_id)
    return out


async def stored_screen_rows_sample(profile_id: str, screen: str, limit: int = DEFAULT_ROW_SAMPLE) -> dict | None:
    """A bounded sample of the rows already in a screen's current version, for the generator to continue from.
    Half the sample is the first rows, half the latest ones. Returns
    {"rows", "total", "fields", "version_no", "screen_version_id"} or None when the screen has no data. Never raises."""
    limit = max(1, int(limit))
    try:
        pool = await _profile_pool(profile_id)
        if pool is None:
            return None
        async with pool.acquire() as conn:
            key = await _find_key(conn, screen)
            if key is None:
                return None
            v = await conn.fetchrow(
                "SELECT id, version_no, row_count, fields FROM dd_screen_versions WHERE screen_key = $1 AND is_current", key
            )
            if v is None or not v["row_count"]:
                return None
            head = (limit + 1) // 2
            tail = limit - head
            rows = await conn.fetch(
                """
                SELECT data FROM (
                    SELECT data, row_index, ROW_NUMBER() OVER (ORDER BY row_index) AS rn, COUNT(*) OVER () AS cnt
                    FROM dd_rows WHERE screen_version_id = $1
                ) t
                WHERE rn <= $2 OR rn > cnt - $3
                ORDER BY row_index
                """,
                v["id"], head, tail,
            )
        return {
            "rows": [_as_json(r["data"]) for r in rows], "total": int(v["row_count"]),
            "fields": _as_json(v["fields"]) or [], "version_no": v["version_no"], "screen_version_id": v["id"],
        }
    except Exception:  # noqa: BLE001
        logger.exception("run_store: could not read a row sample for %s of profile %s", screen, profile_id)
        return None


async def used_identifier_values(profile_id: str, screen: str, field_names: list[str]) -> dict[str, list[str]]:
    """{field name: every distinct value already used in that field} in the screen's current version, so new rows
    never repeat an identifier. At most MAX_IDENTIFIER_VALUES per field. Never raises."""
    out: dict[str, list[str]] = {}
    names = [f for f in dict.fromkeys(field_names or []) if f]
    if not names:
        return out
    try:
        pool = await _profile_pool(profile_id)
        if pool is None:
            return out
        async with pool.acquire() as conn:
            key = await _find_key(conn, screen)
            if key is None:
                return out
            sv_id = await conn.fetchval("SELECT id FROM dd_screen_versions WHERE screen_key = $1 AND is_current", key)
            if sv_id is None:
                return out
            for name in names:
                found = await conn.fetch(
                    "SELECT DISTINCT data ->> $2::text AS v FROM dd_rows "
                    "WHERE screen_version_id = $1 AND (data ->> $2::text) IS NOT NULL LIMIT $3",
                    sv_id, name, MAX_IDENTIFIER_VALUES,
                )
                out[name] = [r["v"] for r in found]
    except Exception:  # noqa: BLE001
        logger.exception("run_store: could not read the used identifiers of %s for profile %s", screen, profile_id)
    return out


async def profile_overview(profile_id: str) -> dict | None:
    """What the profile page's Overview tab shows about the stored data, or None when the profile does not exist.
    Read live from the profile's own database (one profile, a handful of cheap queries)."""
    profile = await profiles_service.get_profile(profile_id)
    if profile is None:
        return None
    out: dict = {
        "profile": {
            "id": profile["id"], "name": profile["name"], "description": profile.get("description"),
            "status": profile.get("status"), "db_name": profile.get("db_name"), "db_status": profile.get("db_status"),
            "db_error": profile.get("db_error"), "created_at": profile.get("created_at"), "updated_at": profile.get("updated_at"),
        },
        "totals": {
            "screens_with_data": 0, "total_rows": 0, "rows_all_versions": 0, "screen_versions": 0,
            "generation_events": 0, "last_generated_at": None, "last_status": None, "last_mode": None, "last_seq_no": None,
        },
        "modules": [],
    }
    pool = await _profile_pool(profile_id)
    if pool is None:
        return out
    async with pool.acquire() as conn:
        t = await conn.fetchrow(
            """
            SELECT COUNT(*) FILTER (WHERE is_current AND row_count > 0)  AS screens_with_data,
                   COALESCE(SUM(row_count) FILTER (WHERE is_current), 0) AS total_rows,
                   COALESCE(SUM(row_count), 0)                           AS rows_all_versions,
                   COUNT(*)                                              AS screen_versions
            FROM dd_screen_versions
            """
        )
        last = await conn.fetchrow(
            "SELECT id, COALESCE(seq_no, version_no) AS seq_no, mode, COALESCE(finished_at, started_at) AS at "
            "FROM dd_runs ORDER BY COALESCE(seq_no, version_no) DESC LIMIT 1"
        )
        events = int(await conn.fetchval("SELECT COUNT(*) FROM dd_runs") or 0)
        mods = await conn.fetch(
            """
            SELECT COALESCE(module, 'Other') AS module, COUNT(*) AS screens, COALESCE(SUM(row_count), 0) AS rows
            FROM dd_screen_versions WHERE is_current AND row_count > 0
            GROUP BY COALESCE(module, 'Other') ORDER BY COALESCE(module, 'Other')
            """
        )
        last_status = None
        if last is not None:
            c = await conn.fetchrow(
                """
                SELECT COUNT(*) FILTER (WHERE COALESCE(action, CASE WHEN status = 'ok' THEN 'new_version' ELSE 'failed' END) IN ('new_version', 'appended')) AS ok,
                       COUNT(*) FILTER (WHERE COALESCE(action, CASE WHEN status = 'ok' THEN 'new_version' ELSE 'failed' END) = 'failed') AS failed
                FROM dd_run_screens WHERE run_id = $1
                """,
                last["id"],
            )
            last_status = stats_service.outcome(int(c["ok"]), int(c["failed"]))
    out["totals"] = {
        "screens_with_data": int(t["screens_with_data"] or 0), "total_rows": int(t["total_rows"] or 0),
        "rows_all_versions": int(t["rows_all_versions"] or 0), "screen_versions": int(t["screen_versions"] or 0),
        "generation_events": events, "last_generated_at": last["at"] if last else None, "last_status": last_status,
        "last_mode": last["mode"] if last else None, "last_seq_no": last["seq_no"] if last else None,
    }
    out["modules"] = [{"module": m["module"], "screens": int(m["screens"]), "rows": int(m["rows"])} for m in mods]
    return out


async def list_screens(profile_id: str) -> list[dict]:
    """The profile's current data: one entry per screen (its current version), grouped by module."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT v.id AS screen_version_id, v.screen_key, v.screen, v.screen_id, v.module, v.kms_module, v.feature_id,
                   v.feature_name, v.version_no, v.row_count, v.status, v.apm_ready, v.created_at, v.updated_at,
                   v.created_run_id, cr.seq_no AS created_seq_no,
                   (SELECT COUNT(*) FROM dd_screen_versions x WHERE x.screen_key = v.screen_key) AS versions,
                   (SELECT MAX(s.run_id) FROM dd_run_screens s WHERE s.screen_version_id = v.id AND s.action = 'appended') AS last_add_run_id,
                   (SELECT COUNT(*) FROM dd_rows r WHERE r.screen_version_id = v.id AND r.push_status = 'saved')  AS pushed_rows,
                   (SELECT COUNT(*) FROM dd_rows r WHERE r.screen_version_id = v.id AND r.push_status = 'failed') AS push_failed_rows
            FROM dd_screen_versions v LEFT JOIN dd_runs cr ON cr.id = v.created_run_id
            WHERE v.is_current
            ORDER BY v.module NULLS LAST, v.screen
            """
        )
    return [dict(r) for r in rows]


async def list_screen_versions(profile_id: str, screen: str) -> list[dict]:
    """Every version of one screen, newest first, with the event that created it and the rows added to it since."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        return []
    async with pool.acquire() as conn:
        key = await _find_key(conn, screen)
        if key is None:
            return []
        rows = await conn.fetch(
            """
            SELECT v.id AS screen_version_id, v.screen_key, v.screen, v.version_no, v.is_current, v.row_count, v.status,
                   v.created_at, v.updated_at, v.created_run_id, cr.seq_no AS created_seq_no, cr.mode AS created_mode,
                   COALESCE((SELECT SUM(s.rows_added) FROM dd_run_screens s
                             WHERE s.screen_version_id = v.id AND s.action = 'appended'), 0) AS appended_rows,
                   (SELECT MAX(s.run_id) FROM dd_run_screens s WHERE s.screen_version_id = v.id AND s.action = 'appended') AS last_add_run_id,
                   (SELECT COUNT(*) FROM dd_run_screens s WHERE s.screen_version_id = v.id AND s.action IN ('new_version', 'appended')) AS events
            FROM dd_screen_versions v LEFT JOIN dd_runs cr ON cr.id = v.created_run_id
            WHERE v.screen_key = $1
            ORDER BY v.version_no DESC
            """,
            key,
        )
    return [dict(r) for r in rows]


async def get_rows(
    profile_id: str,
    screen_version_id: int,
    offset: int = 0,
    limit: int = 50,
    q: str | None = None,
    only_run_id: int | None = None,
    exclude_run_id: int | None = None,
    scope: str | None = None,
    push: str | None = None,
) -> dict | None:
    """One page of the rows of a screen version, or None when the version does not exist.

    q               keeps rows whose values contain this text (case-insensitive)
    only_run_id     keeps only rows added by that generation event
    exclude_run_id  leaves those out
    scope           "new" = only the rows the version's latest "add rows" added; "existing" = all the others;
                    anything else (or None) = all rows. A version nobody added rows to has no "new" rows.
    push            "saved" = rows APM accepted; "failed" = the last push was rejected; "new" = never pushed;
                    "unsaved" = not saved in APM (never pushed or failed); anything else = all rows
    Every row carries is_new: True when it was added by the version's latest "add rows" event, and its push state
    (push_status / push_message / pushed_at / push_target)."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        return None
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    async with pool.acquire() as conn:
        v = await conn.fetchrow(
            """
            SELECT v.id, v.screen_key, v.screen, v.version_no, v.is_current, v.row_count, v.fields, v.created_run_id,
                   (SELECT MAX(s.run_id) FROM dd_run_screens s WHERE s.screen_version_id = v.id AND s.action = 'appended') AS new_run_id
            FROM dd_screen_versions v WHERE v.id = $1
            """,
            screen_version_id,
        )
        if v is None:
            return None

        conds = ["screen_version_id = $1"]
        args: list = [screen_version_id]
        if q and q.strip():
            args.append(q.strip().lower())
            conds.append(f"position(${len(args)}::text in lower(data::text)) > 0")
        if scope == "new":
            if v["new_run_id"] is None:
                conds.append("FALSE")
            else:
                args.append(int(v["new_run_id"]))
                conds.append(f"run_id = ${len(args)}")
        elif scope == "existing" and v["new_run_id"] is not None:
            args.append(int(v["new_run_id"]))
            conds.append(f"run_id <> ${len(args)}")
        if push == "saved":
            conds.append("push_status = 'saved'")
        elif push == "failed":
            conds.append("push_status = 'failed'")
        elif push == "new":
            conds.append("push_status IS NULL")
        elif push == "unsaved":
            conds.append("push_status IS DISTINCT FROM 'saved'")
        if only_run_id is not None:
            args.append(int(only_run_id))
            conds.append(f"run_id = ${len(args)}")
        if exclude_run_id is not None:
            args.append(int(exclude_run_id))
            conds.append(f"run_id <> ${len(args)}")
        where = " AND ".join(conds)

        filtered = int(await conn.fetchval(f"SELECT COUNT(*) FROM dd_rows WHERE {where}", *args) or 0)
        rows = await conn.fetch(
            f"SELECT id, row_index, run_id, edited, source, data, push_status, push_message, pushed_at, push_target "
            f"FROM dd_rows WHERE {where} "
            f"ORDER BY row_index LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}",
            *args, limit, offset,
        )
        # push totals of the WHOLE version (not just this page or search)
        pt = await conn.fetchrow(
            "SELECT COUNT(*) FILTER (WHERE push_status = 'saved') AS saved, "
            "COUNT(*) FILTER (WHERE push_status = 'failed') AS failed FROM dd_rows WHERE screen_version_id = $1",
            screen_version_id,
        )

    new_run_id = v["new_run_id"]
    return {
        "screen_version_id": v["id"], "screen_key": v["screen_key"], "screen": v["screen"],
        "version_no": v["version_no"], "is_current": v["is_current"], "fields": _as_json(v["fields"]) or [],
        "total": int(v["row_count"] or 0), "filtered_total": filtered, "offset": offset, "limit": limit,
        "created_run_id": v["created_run_id"], "new_run_id": new_run_id,
        "pushed_total": int(pt["saved"] or 0), "push_failed_total": int(pt["failed"] or 0),
        "rows": [
            {
                "id": r["id"], "row_index": r["row_index"], "run_id": r["run_id"], "edited": r["edited"], "source": r["source"],
                "is_new": new_run_id is not None and r["run_id"] == new_run_id,
                "push_status": r["push_status"], "push_message": r["push_message"],
                "pushed_at": r["pushed_at"], "push_target": r["push_target"],
                "data": _as_json(r["data"]),
            }
            for r in rows
        ],
    }


async def record_push(
    profile_id: str, *, ok: bool, message: str | None, target: str | None,
    row_id: int | None = None, screen_id: str | None = None, screen: str | None = None, row: dict | None = None,
    pushed_values: dict | None = None,
) -> int | None:
    """Remember on the STORED row that it was pushed to APM (or that the push failed), so the state is still there
    whenever the profile's data is opened again. Never raises. Returns the id of the row it marked, or None.

    The row is found by row_id (the profile data page sends it). Without one (a push from the Generator) it is found by
    its values in this screen: a row that is not saved yet is preferred, then the current version, then the newest.
    A failed push never overwrites a row that is already saved."""
    try:
        pool = await _profile_pool(profile_id)
        if pool is None:
            return None
        async with pool.acquire() as conn:
            if row_id is None:
                if row is None or not (screen_id or screen):
                    return None
                keys = [screen_key(screen_id, screen)]
                if screen and str(screen).strip().upper() not in keys:
                    keys.append(str(screen).strip().upper())
                row_id = await conn.fetchval(
                    """
                    SELECT r.id FROM dd_rows r JOIN dd_screen_versions v ON v.id = r.screen_version_id
                    WHERE v.screen_key = ANY($1::text[]) AND r.data = $2::jsonb
                    ORDER BY (r.push_status IS DISTINCT FROM 'saved') DESC, v.is_current DESC, r.id DESC
                    LIMIT 1
                    """,
                    keys, row,
                )
                if row_id is None:
                    return None
            if ok:
                done = await conn.fetchval(
                    "UPDATE dd_rows SET push_status = 'saved', push_message = NULL, pushed_at = NOW(), push_target = $2 "
                    "WHERE id = $1 RETURNING id",
                    row_id, target,
                )
                if done is not None and pushed_values:
                    # the row must show what APM now holds (a code that was made unique, a value cut to fit its column)
                    await conn.execute("UPDATE dd_rows SET data = data || $2::jsonb WHERE id = $1", row_id, pushed_values)
            else:
                done = await conn.fetchval(
                    "UPDATE dd_rows SET push_status = 'failed', push_message = $2, pushed_at = NOW(), push_target = $3 "
                    "WHERE id = $1 AND push_status IS DISTINCT FROM 'saved' RETURNING id",
                    row_id, (message or "Not saved")[:1000], target,
                )
            return done
    except Exception:  # noqa: BLE001 -- the push itself already happened; losing the note must not break it
        logger.exception("run_store: could not record the push result for profile %s", profile_id)
        return None


async def set_current_version(profile_id: str, screen: str, version_no: int) -> dict:
    """Restore an older version: it becomes the screen's current version (the other versions are kept; nothing is
    copied). Returns {"ok", "changed", "screen", "screen_key", "version_no", "previous_version_no", "error"}."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        return {"ok": False, "error": "This profile has no database yet."}
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)
            key = await _find_key(conn, screen)
            target = None if key is None else await conn.fetchrow(
                "SELECT id, screen, row_count, is_current FROM dd_screen_versions WHERE screen_key = $1 AND version_no = $2",
                key, int(version_no),
            )
            if target is None:
                return {"ok": False, "error": f"Version v{version_no} of this screen was not found."}
            previous = await conn.fetchval(
                "SELECT version_no FROM dd_screen_versions WHERE screen_key = $1 AND is_current", key
            )
            if target["is_current"]:
                return {"ok": True, "changed": False, "screen": target["screen"], "screen_key": key,
                        "version_no": int(version_no), "previous_version_no": previous}
            await conn.execute("UPDATE dd_screen_versions SET is_current = FALSE WHERE screen_key = $1 AND is_current", key)
            await conn.execute("UPDATE dd_screen_versions SET is_current = TRUE, updated_at = NOW() WHERE id = $1", target["id"])
    result = {"ok": True, "changed": True, "screen": target["screen"], "screen_key": key,
              "version_no": int(version_no), "previous_version_no": previous}

    # history + summary numbers in the main database (best effort: the restore itself is already done)
    try:
        profile = await profiles_service.get_profile(profile_id)
        await audit_service.log(
            entity_type="generation", action="restored", profile_id=profile_id,
            entity_id=key, entity_name=target["screen"],
            summary=f"Restored v{version_no} of '{target['screen']}' as the current version"
                    + (f" (was v{previous})." if previous else "."),
            meta={"screen_key": key, "version_no": int(version_no), "previous_version_no": previous,
                  "profile_name": (profile or {}).get("name"), "rows": target["row_count"]},
        )
        await stats_service.sync_profile(profile_id, [])
    except Exception:  # noqa: BLE001
        logger.exception("run_store: restored v%s of %s but could not update the history/summary", version_no, screen)
    return result


# ══ deleting generated data ═══════════════════════════════════════════════════
#
# What a delete does, and does not do:
#   - It removes the stored ROWS (and the screen versions that held them) from the profile's own database.
#   - The generation EVENTS (the history of what each Generate click did) are kept; they simply no longer point at the
#     deleted versions.
#   - Rows already pushed to APM stay in APM, and their unique keys stay remembered (ddpa_used_keys, source "pushed" /
#     "apm_duplicate"), because APM still holds them.
#   - Unique keys that were only GENERATED (never pushed) are forgotten once the screen has no data left in this profile,
#     so a fresh generation starts again from the beginning instead of skipping numbers forever.


async def _forget_generated_keys(profile_id: str, screen_keys: list[str] | None) -> int:
    """Forget the generated-only unique keys of this profile: for the given screens, or (None) for every screen.
    Never raises; returns how many were forgotten."""
    try:
        async with get_pool().acquire() as conn:
            if screen_keys is None:
                done = await conn.execute(
                    "DELETE FROM ddpa_used_keys WHERE profile_id = $1 AND source = 'generated'", profile_id
                )
            else:
                done = await conn.execute(
                    "DELETE FROM ddpa_used_keys WHERE profile_id = $1 AND source = 'generated' AND screen_key = ANY($2::text[])",
                    profile_id, screen_keys,
                )
        return int(str(done).split()[-1])
    except Exception:  # noqa: BLE001
        logger.exception("run_store: could not forget the generated unique keys of profile %s", profile_id)
        return 0


async def _after_delete(profile_id: str, *, entity_id: str | None, entity_name: str, summary: str, meta: dict) -> None:
    """History entry + refreshed summary numbers in the main database. Best effort: the delete itself is already done."""
    try:
        profile = await profiles_service.get_profile(profile_id)
        await audit_service.log(
            entity_type="generation", action="deleted", profile_id=profile_id,
            entity_id=entity_id, entity_name=entity_name, summary=summary,
            meta={**meta, "profile_name": (profile or {}).get("name")},
        )
        await stats_service.sync_profile(profile_id, [])
    except Exception:  # noqa: BLE001
        logger.exception("run_store: deleted data of profile %s but could not update the history/summary", profile_id)


async def delete_screen_version(profile_id: str, screen: str, version_no: int) -> dict:
    """Delete ONE version of a screen (its rows go with it). If it was the current version, the newest remaining
    version becomes current. Returns {"ok", "screen", "screen_key", "version_no", "rows_deleted", "remaining_versions",
    "new_current_version_no", "keys_forgotten", "error"}."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        return {"ok": False, "error": "This profile has no database yet."}
    new_current = None
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)
            key = await _find_key(conn, screen)
            target = None if key is None else await conn.fetchrow(
                "SELECT id, screen, screen_id, is_current FROM dd_screen_versions WHERE screen_key = $1 AND version_no = $2",
                key, int(version_no),
            )
            if target is None:
                return {"ok": False, "error": f"Version v{version_no} of this screen was not found."}
            rows_deleted = int(await conn.fetchval("SELECT COUNT(*) FROM dd_rows WHERE screen_version_id = $1", target["id"]) or 0)
            await conn.execute("DELETE FROM dd_screen_versions WHERE id = $1", target["id"])  # its rows cascade
            if target["is_current"]:
                new_current = await conn.fetchval(
                    "UPDATE dd_screen_versions SET is_current = TRUE, updated_at = NOW() WHERE id = ("
                    "  SELECT id FROM dd_screen_versions WHERE screen_key = $1 ORDER BY version_no DESC LIMIT 1"
                    ") RETURNING version_no",
                    key,
                )
            remaining = int(await conn.fetchval("SELECT COUNT(*) FROM dd_screen_versions WHERE screen_key = $1", key) or 0)

    keys_forgotten = 0
    if remaining == 0:
        keys_forgotten = await _forget_generated_keys(profile_id, [key, str(target["screen"]).strip().upper()])
    await _after_delete(
        profile_id, entity_id=key, entity_name=target["screen"],
        summary=f"Deleted v{version_no} of '{target['screen']}' ({rows_deleted} row(s))"
                + (f"; v{new_current} is now the current version." if new_current else "."),
        meta={"screen_key": key, "version_no": int(version_no), "rows_deleted": rows_deleted, "remaining_versions": remaining},
    )
    return {"ok": True, "screen": target["screen"], "screen_key": key, "version_no": int(version_no),
            "rows_deleted": rows_deleted, "remaining_versions": remaining, "new_current_version_no": new_current,
            "keys_forgotten": keys_forgotten}


async def delete_screen_versions(profile_id: str, screen: str) -> dict:
    """Delete EVERY version of one screen: the screen has no data in this profile afterwards."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        return {"ok": False, "error": "This profile has no database yet."}
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)
            key = await _find_key(conn, screen)
            if key is None:
                return {"ok": False, "error": "This screen has no stored data."}
            name = await conn.fetchval("SELECT screen FROM dd_screen_versions WHERE screen_key = $1 ORDER BY version_no DESC LIMIT 1", key)
            versions = int(await conn.fetchval("SELECT COUNT(*) FROM dd_screen_versions WHERE screen_key = $1", key) or 0)
            rows_deleted = int(await conn.fetchval(
                "SELECT COUNT(*) FROM dd_rows r JOIN dd_screen_versions v ON v.id = r.screen_version_id WHERE v.screen_key = $1", key) or 0)
            await conn.execute("DELETE FROM dd_screen_versions WHERE screen_key = $1", key)

    keys_forgotten = await _forget_generated_keys(profile_id, [key, str(name).strip().upper()])
    await _after_delete(
        profile_id, entity_id=key, entity_name=name,
        summary=f"Deleted all {versions} version(s) of '{name}' ({rows_deleted} row(s)).",
        meta={"screen_key": key, "versions_deleted": versions, "rows_deleted": rows_deleted},
    )
    return {"ok": True, "screen": name, "screen_key": key, "versions_deleted": versions,
            "rows_deleted": rows_deleted, "keys_forgotten": keys_forgotten}


async def clear_profile_data(profile_id: str) -> dict:
    """Delete ALL generated data of a profile: every version of every screen. The profile, its database, its settings and
    its generation history stay."""
    pool = await _profile_pool(profile_id)
    if pool is None:
        return {"ok": False, "error": "This profile has no database yet."}
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)
            screens = int(await conn.fetchval("SELECT COUNT(DISTINCT screen_key) FROM dd_screen_versions") or 0)
            versions = int(await conn.fetchval("SELECT COUNT(*) FROM dd_screen_versions") or 0)
            rows_deleted = int(await conn.fetchval("SELECT COUNT(*) FROM dd_rows") or 0)
            await conn.execute("DELETE FROM dd_screen_versions")           # their rows cascade
            await conn.execute("DELETE FROM dd_rows WHERE screen_version_id IS NULL")  # rows left over from before versions per screen
            await conn.execute("DELETE FROM dd_entities")                  # the connected universe goes with the data it was written for

    keys_forgotten = await _forget_generated_keys(profile_id, None)
    await _after_delete(
        profile_id, entity_id=profile_id, entity_name="All screens",
        summary=f"Deleted all generated data: {screens} screen(s), {versions} version(s), {rows_deleted} row(s).",
        meta={"screens_deleted": screens, "versions_deleted": versions, "rows_deleted": rows_deleted},
    )
    return {"ok": True, "screens_deleted": screens, "versions_deleted": versions,
            "rows_deleted": rows_deleted, "keys_forgotten": keys_forgotten}


# ══ reading: generation events (what the old "runs" listing returned) ═════════

_RUNS_SQL = """
SELECT r.id,
       COALESCE(r.seq_no, r.version_no) AS seq_no,
       COALESCE(r.seq_no, r.version_no) AS version_no,
       (COALESCE(r.seq_no, r.version_no) = (SELECT MAX(COALESCE(seq_no, version_no)) FROM dd_runs)) AS is_current,
       r.top_up, r.domain, r.subdomain, r.geography, r.resolved_geography,
       r.mode, r.seed, r.note, r.started_at, r.finished_at,
       (r.status = 'completed' AND r.params->'dependency_plan'->>'version' = '1') AS replayable,
       (r.params->>'duration_seconds')::float AS duration_seconds,
       COUNT(s.id) AS screens,
       COUNT(s.id) FILTER (WHERE s.status = 'ok' AND COALESCE(s.action, 'new_version') <> 'reused') AS ok_screens,
       COUNT(s.id) FILTER (WHERE s.status <> 'ok') AS error_screens,
       COUNT(s.id) FILTER (WHERE s.action = 'new_version') AS screens_new_version,
       COUNT(s.id) FILTER (WHERE s.action = 'appended') AS screens_appended,
       COUNT(s.id) FILTER (WHERE s.action = 'reused') AS screens_reused,
       COALESCE(SUM(s.rows_added), 0) AS row_count
FROM dd_runs r LEFT JOIN dd_run_screens s ON s.run_id = r.id
GROUP BY r.id ORDER BY COALESCE(r.seq_no, r.version_no) DESC
"""


def _shape(row: asyncpg.Record, profile: dict) -> dict:
    d = dict(row)
    d["row_count"] = int(d["row_count"] or 0)
    d["status"] = stats_service.outcome(d["ok_screens"], d["error_screens"])
    d["last_activity"] = d["finished_at"] or d["started_at"]
    d["profile_id"] = profile["id"]
    d["profile_name"] = profile.get("name") or profile["id"]
    return d


async def _runs_for_profile(profile: dict) -> list[dict]:
    db_name = profile.get("db_name") or profile_db.db_name_for(profile["id"])
    pool = await profile_db.get_profile_pool(db_name)
    async with pool.acquire() as conn:
        rows = await conn.fetch(_RUNS_SQL)
    return [_shape(r, profile) for r in rows]


async def list_runs(profile_id: str) -> list[dict]:
    """Generation events of one profile, newest first, with screen and row totals. (version_no = the event's number.)"""
    profile = await profiles_service.get_profile(profile_id)
    if not profile or profile.get("db_status") != "ready":
        return []
    return await _runs_for_profile(profile)


async def list_all_runs(limit: int | None = None) -> list[dict]:
    """Generation events of every profile, most recently active first. A profile whose database cannot be read is
    skipped (and logged) so one broken profile never hides the others. Profiles are read one after another because
    only a few profile pools are kept open at once. (Phase 3 moves the Dashboard to the summary tables instead.)"""
    out: list[dict] = []
    for profile in await profiles_service.list_profiles():
        if profile.get("db_status") != "ready":
            continue
        try:
            out.extend(await _runs_for_profile(profile))
        except Exception:  # noqa: BLE001
            logger.exception("run_store: could not read the generations of profile %s", profile.get("id"))
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    out.sort(key=lambda r: r["last_activity"] or oldest, reverse=True)
    return out[:limit] if limit else out


# ══ bundles (downloads) ═══════════════════════════════════════════════════════

def _screen_entry(v, rows: list, manifests: list | None = None) -> dict:
    return {
        "screen": v["screen"], "screen_id": v["screen_id"], "module": v["module"], "kms_module": v["kms_module"],
        "feature_id": v["feature_id"], "feature_name": v["feature_name"], "status": v["status"],
        "apm_ready": v["apm_ready"], "version_no": v["version_no"], "is_current": v["is_current"],
        "fields": _as_json(v["fields"]) or [], "row_count": len(rows), "rows": rows,
        "row_manifest": manifests or [],
    }


def order_portable_screens(screens: list[dict]) -> tuple[list[dict], bool]:
    """Order a current bundle by stored references; flag incomplete/mixed-version datasets."""
    indexed = {s["screen_id"]: s for s in screens}
    keys, needs = set(), {sid: set() for sid in indexed}
    if not screens or len(indexed) != len(screens):
        return screens, False
    for sid, screen in indexed.items():
        manifests = screen.get("row_manifest") or []
        if len(manifests) != len(screen["rows"]):
            return screens, False
        for m in manifests:
            if not m or not m.get("key") or (sid, m["key"]) in keys:
                return screens, False
            keys.add((sid, m["key"]))
    for sid, screen in indexed.items():
        for m in screen["row_manifest"]:
            for ref in m.get("links", {}).values():
                parent = ref.get("screen_id")
                if (parent, ref.get("key")) not in keys:
                    return screens, False
                needs[sid].add(parent)
    order, done = [], set()
    while len(done) < len(indexed):
        ready = [sid for sid in indexed if sid not in done and needs[sid] <= done]
        if not ready:
            return screens, False
        order.extend(indexed[sid] for sid in ready)
        done.update(ready)
    return order, True


async def get_bundle(profile_id: str, run_id: int) -> dict | None:
    """What ONE generation event stored (its details, the screens it touched and the rows it added) as one
    JSON-ready dict, or None. For an old run this is the whole old version, exactly as before."""
    profile = await profiles_service.get_profile(profile_id)
    if not profile or profile.get("db_status") != "ready":
        return None
    pool = await profile_db.get_profile_pool(profile.get("db_name") or profile_db.db_name_for(profile_id))
    async with pool.acquire() as conn:
        run = await conn.fetchrow("SELECT * FROM dd_runs WHERE id = $1", run_id)
        if run is None:
            return None
        screens = await conn.fetch(
            """
            SELECT s.*, v.version_no AS screen_version_no
            FROM dd_run_screens s LEFT JOIN dd_screen_versions v ON v.id = s.screen_version_id
            WHERE s.run_id = $1 ORDER BY s.id
            """,
            run_id,
        )
        rows = await conn.fetch(
            "SELECT s.id AS run_screen_id, r.data, r.replay_manifest FROM dd_run_screens s JOIN dd_rows r "
            "ON (r.run_screen_id=s.id OR (s.action='reused' AND r.id IN "
            "(SELECT jsonb_array_elements_text(COALESCE(s.reused_row_ids, '[]'::jsonb))::bigint))) "
            "WHERE s.run_id=$1 ORDER BY s.id, r.row_index", run_id
        )

    rows_by_screen: dict[int, list] = {}
    manifests_by_screen: dict[int, list] = {}
    for r in rows:
        rows_by_screen.setdefault(r["run_screen_id"], []).append(_as_json(r["data"]))
        manifests_by_screen.setdefault(r["run_screen_id"], []).append(_as_json(r["replay_manifest"]))

    version = {k: run[k] for k in (
        "top_up", "domain", "subdomain", "geography", "resolved_geography",
        "mode", "seed", "note", "started_at", "finished_at",
    )}
    version["seq_no"] = run["seq_no"] if run["seq_no"] is not None else run["version_no"]
    version["version_no"] = version["seq_no"]  # the generation number; kept under this name for older downloads
    version["is_current"] = False
    version["duration_seconds"] = (run["params"] or {}).get("duration_seconds")
    version["logs"] = (run["params"] or {}).get("logs") or []
    version["tokens"] = (run["params"] or {}).get("tokens")
    return {
        "format": "demo-data-bundle",
        "format_version": 3 if (_as_json(run["params"]) or {}).get("dependency_plan") else 1,
        "run_status": run["status"],
        "dependency_plan": (_as_json(run["params"]) or {}).get("dependency_plan"),
        "exported_at": datetime.now(timezone.utc),
        "profile": {"id": profile["id"], "name": profile.get("name")},
        "version": version,
        "screens": [
            {
                "screen": s["screen"], "screen_id": s["screen_id"], "module": s["module"], "kms_module": s["kms_module"],
                "feature_id": s["feature_id"], "feature_name": s["feature_name"],
                "status": s["status"], "message": s["message"], "apm_ready": s["apm_ready"],
                "action": s["action"], "screen_version_no": s["screen_version_no"], "rows_added": s["rows_added"],
                "fields": s["fields"], "row_count": len(rows_by_screen.get(s["id"], [])),
                "rows": rows_by_screen.get(s["id"], []),
                "row_manifest": manifests_by_screen.get(s["id"], []),
            }
            for s in screens
        ],
    }


async def _version_rows(conn: asyncpg.Connection, screen_version_id: int) -> list:
    rows = await conn.fetch(
        "SELECT data FROM dd_rows WHERE screen_version_id = $1 ORDER BY row_index", screen_version_id
    )
    return [_as_json(r["data"]) for r in rows]


async def _version_manifests(conn: asyncpg.Connection, screen_version_id: int) -> list:
    rows = await conn.fetch("SELECT replay_manifest FROM dd_rows WHERE screen_version_id=$1 ORDER BY row_index",
                            screen_version_id)
    return [_as_json(r["replay_manifest"]) for r in rows]


async def get_screen_version_bundle(profile_id: str, screen_version_id: int) -> dict | None:
    """One version of one screen, with all its rows (including rows added later), or None."""
    profile = await profiles_service.get_profile(profile_id)
    if not profile or profile.get("db_status") != "ready":
        return None
    pool = await profile_db.get_profile_pool(profile.get("db_name") or profile_db.db_name_for(profile_id))
    async with pool.acquire() as conn:
        v = await conn.fetchrow("SELECT * FROM dd_screen_versions WHERE id = $1", screen_version_id)
        if v is None:
            return None
        rows = await _version_rows(conn, screen_version_id)
        manifests = await _version_manifests(conn, screen_version_id)
    return {
        "format": "demo-data-bundle",
        "format_version": 2,
        "scope": "screen_version",
        "exported_at": datetime.now(timezone.utc),
        "profile": {"id": profile["id"], "name": profile.get("name")},
        "screens": [_screen_entry(v, rows, manifests)],
    }


async def get_current_bundle(profile_id: str) -> dict | None:
    """The profile's current data: the current version of every screen, with all rows, or None."""
    profile = await profiles_service.get_profile(profile_id)
    if not profile or profile.get("db_status") != "ready":
        return None
    pool = await profile_db.get_profile_pool(profile.get("db_name") or profile_db.db_name_for(profile_id))
    async with pool.acquire() as conn:
        versions = await conn.fetch(
            "SELECT * FROM dd_screen_versions WHERE is_current ORDER BY module NULLS LAST, screen"
        )
        screens = [_screen_entry(v, await _version_rows(conn, v["id"]), await _version_manifests(conn, v["id"]))
                   for v in versions]
    screens, portable = order_portable_screens(screens)
    return {
        "format": "demo-data-bundle",
        "format_version": 2,
        "scope": "current",
        "portable_dependencies_complete": portable,
        "dependency_order": [s["screen_id"] for s in screens] if portable else [],
        "exported_at": datetime.now(timezone.utc),
        "profile": {"id": profile["id"], "name": profile.get("name")},
        "screens": screens,
    }


# ══ editing rows by hand ══════════════════════════════════════════════════════

_FIND_ROW_SQL = (
    "SELECT id FROM dd_rows WHERE screen_version_id = $1 AND data = $2::jsonb "
    "ORDER BY (push_status IS DISTINCT FROM 'saved') DESC, id LIMIT 1"
)


async def _renumber(conn: asyncpg.Connection, screen_version_id: int) -> int:
    await conn.execute(
        "UPDATE dd_rows r SET row_index = n.rn - 1 FROM ("
        "  SELECT id, ROW_NUMBER() OVER (ORDER BY row_index, id) AS rn FROM dd_rows WHERE screen_version_id = $1"
        ") n WHERE r.id = n.id AND r.row_index <> n.rn - 1",
        screen_version_id,
    )
    total = int(await conn.fetchval("SELECT COUNT(*) FROM dd_rows WHERE screen_version_id = $1", screen_version_id) or 0)
    await conn.execute("UPDATE dd_screen_versions SET row_count = $2, updated_at = NOW() WHERE id = $1", screen_version_id, total)
    return total


async def _append_manual(conn: asyncpg.Connection, version, rows: list[dict], after_row_id: int | None = None) -> list[dict] | None:
    link = await conn.fetchrow(
        "SELECT id, run_id FROM dd_run_screens WHERE screen_version_id = $1 ORDER BY id DESC LIMIT 1", version["id"]
    )
    if link is None:
        return None
    start = None
    if after_row_id is not None:
        pos = await conn.fetchval(
            "SELECT row_index FROM dd_rows WHERE id = $1 AND screen_version_id = $2", after_row_id, version["id"]
        )
        if pos is not None:
            await conn.execute(
                "UPDATE dd_rows SET row_index = row_index + $3 WHERE screen_version_id = $1 AND row_index > $2",
                version["id"], pos, len(rows),
            )
            start = pos + 1
    if start is None:
        start = int(await conn.fetchval("SELECT COALESCE(MAX(row_index), -1) + 1 FROM dd_rows WHERE screen_version_id = $1", version["id"]))
    made = []
    for i, data in enumerate(rows):
        rid = await conn.fetchval(
            "INSERT INTO dd_rows (run_screen_id, run_id, screen, row_index, data, screen_version_id, edited, source) "
            "VALUES ($1, $2, $3, $4, $5::jsonb, $6, TRUE, 'manual') RETURNING id",
            link["id"], link["run_id"], version["screen"], start + i, data, version["id"],
        )
        made.append({"id": rid, "row_index": start + i})
    return made


async def _remember_keys(profile_id: str, key: str, fields, rows: list[dict]) -> None:
    try:
        from service import key_history
        names = key_history.identifier_field_names(_as_json(fields) or [])
        if names:
            await key_history._record(profile_id, key, {n: [r.get(n) for r in rows] for n in names}, "generated")
    except Exception:
        logger.exception("run_store: could not remember the identifiers of the edited rows of profile %s", profile_id)


async def _after_edit(profile_id: str, *, entity_id: str | None, entity_name: str, summary: str, meta: dict) -> None:
    try:
        profile = await profiles_service.get_profile(profile_id)
        await audit_service.log(
            entity_type="generation", action="updated", profile_id=profile_id,
            entity_id=entity_id, entity_name=entity_name, summary=summary,
            meta={**meta, "profile_name": (profile or {}).get("name")},
        )
        await stats_service.sync_profile(profile_id, [])
    except Exception:
        logger.exception("run_store: edited data of profile %s but could not update the history/summary", profile_id)


async def add_rows(profile_id: str, screen_version_id: int, rows: list[dict], after_row_id: int | None = None) -> dict:
    pool = await _profile_pool(profile_id)
    if pool is None:
        return {"ok": False, "status": 404, "error": "This profile has no database yet."}
    if not rows:
        return {"ok": False, "status": 400, "error": "There are no rows to add."}
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)
            version = await conn.fetchrow(
                "SELECT id, screen, screen_key, fields FROM dd_screen_versions WHERE id = $1", screen_version_id
            )
            if version is None:
                return {"ok": False, "status": 404, "error": "Version not found."}
            made = await _append_manual(conn, version, rows, after_row_id)
            if made is None:
                return {"ok": False, "status": 409, "error": "This version has no generation record the rows can be attached to."}
            total = await _renumber(conn, screen_version_id)
            fresh = await conn.fetch("SELECT id, row_index FROM dd_rows WHERE id = ANY($1::bigint[]) ORDER BY row_index", [m["id"] for m in made])
    await _remember_keys(profile_id, version["screen_key"], version["fields"], rows)
    await _after_edit(
        profile_id, entity_id=version["screen_key"], entity_name=version["screen"],
        summary=f"Added {len(rows)} row(s) by hand to '{version['screen']}'",
        meta={"screen_key": version["screen_key"], "screen_version_id": screen_version_id, "rows_added": len(rows)},
    )
    return {"ok": True, "screen": version["screen"], "row_count": total, "rows": [{"id": r["id"], "row_index": r["row_index"]} for r in fresh]}


async def update_row(profile_id: str, row_id: int, data: dict) -> dict:
    pool = await _profile_pool(profile_id)
    if pool is None:
        return {"ok": False, "status": 404, "error": "This profile has no database yet."}
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)
            r = await conn.fetchrow(
                "SELECT r.id, r.push_status, r.screen_version_id, v.screen, v.screen_key, v.fields "
                "FROM dd_rows r JOIN dd_screen_versions v ON v.id = r.screen_version_id WHERE r.id = $1",
                row_id,
            )
            if r is None:
                return {"ok": False, "status": 404, "error": "Row not found."}
            if r["push_status"] == "saved":
                return {"ok": False, "status": 409, "error": "This row is already saved in APM, so it cannot be edited here."}
            await conn.execute(
                "UPDATE dd_rows SET data = $2::jsonb, edited = TRUE, "
                "source = CASE WHEN source = 'manual' THEN 'manual' ELSE 'edited' END, "
                "push_message = CASE WHEN push_status = 'failed' THEN NULL ELSE push_message END, "
                "push_status = CASE WHEN push_status = 'failed' THEN NULL ELSE push_status END "
                "WHERE id = $1",
                row_id, data,
            )
            await conn.execute("UPDATE dd_screen_versions SET updated_at = NOW() WHERE id = $1", r["screen_version_id"])
    await _remember_keys(profile_id, r["screen_key"], r["fields"], [data])
    await _after_edit(
        profile_id, entity_id=r["screen_key"], entity_name=r["screen"],
        summary=f"Edited a row of '{r['screen']}'",
        meta={"screen_key": r["screen_key"], "screen_version_id": r["screen_version_id"], "row_id": row_id},
    )
    return {"ok": True, "row_id": row_id, "screen": r["screen"]}


async def delete_rows(profile_id: str, row_ids: list[int]) -> dict:
    pool = await _profile_pool(profile_id)
    if pool is None:
        return {"ok": False, "status": 404, "error": "This profile has no database yet."}
    ids = [int(i) for i in row_ids]
    if not ids:
        return {"ok": False, "status": 400, "error": "There are no rows to delete."}
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)
            gone = await conn.fetch("DELETE FROM dd_rows WHERE id = ANY($1::bigint[]) RETURNING screen_version_id, screen", ids)
            if not gone:
                return {"ok": False, "status": 404, "error": "Rows not found."}
            totals = {}
            for vid in {g["screen_version_id"] for g in gone}:
                totals[vid] = await _renumber(conn, vid)
            keys = await conn.fetch("SELECT id, screen, screen_key FROM dd_screen_versions WHERE id = ANY($1::bigint[])", list(totals))
    for k in keys:
        n = sum(1 for g in gone if g["screen_version_id"] == k["id"])
        await _after_edit(
            profile_id, entity_id=k["screen_key"], entity_name=k["screen"],
            summary=f"Deleted {n} row(s) of '{k['screen']}'",
            meta={"screen_key": k["screen_key"], "screen_version_id": k["id"], "rows_deleted": n},
        )
    return {"ok": True, "rows_deleted": len(gone), "row_counts": {str(v): t for v, t in totals.items()}}


async def apply_generator_changes(
    profile_id: str, screen_id: str | None, screen: str,
    edits: list[dict], adds: list[dict], deletes: list[dict],
) -> dict:
    pool = await _profile_pool(profile_id)
    if pool is None:
        return {"ok": False, "status": 404, "error": "This profile has no database yet."}
    keys = [screen_key(screen_id, screen)]
    if screen and str(screen).strip().upper() not in keys:
        keys.append(str(screen).strip().upper())
    edited = added = deleted = missed = 0
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _ADVISORY_LOCK_KEY)
            version = await conn.fetchrow(
                "SELECT id, screen, screen_key, fields FROM dd_screen_versions "
                "WHERE screen_key = ANY($1::text[]) AND is_current ORDER BY version_no DESC LIMIT 1",
                keys,
            )
            if version is None:
                return {"ok": False, "status": 404, "error": "This screen has no stored data in the profile, so the changes could not be saved."}
            vid = version["id"]
            for e in edits:
                rid = await conn.fetchval(_FIND_ROW_SQL, vid, e["original"])
                saved = rid is not None and await conn.fetchval("SELECT push_status = 'saved' FROM dd_rows WHERE id = $1", rid)
                if rid is None or saved:
                    missed += 1
                    continue
                await conn.execute(
                    "UPDATE dd_rows SET data = $2::jsonb, edited = TRUE, "
                    "source = CASE WHEN source = 'manual' THEN 'manual' ELSE 'edited' END WHERE id = $1",
                    rid, e["data"],
                )
                edited += 1
            for d in deletes:
                rid = await conn.fetchval(_FIND_ROW_SQL, vid, d)
                if rid is None:
                    missed += 1
                    continue
                await conn.execute("DELETE FROM dd_rows WHERE id = $1", rid)
                deleted += 1
            if adds:
                made = await _append_manual(conn, version, adds)
                if made is None:
                    missed += len(adds)
                else:
                    added = len(made)
            total = await _renumber(conn, vid)
    await _remember_keys(profile_id, version["screen_key"], version["fields"], [e["data"] for e in edits] + list(adds))
    if edited or added or deleted:
        await _after_edit(
            profile_id, entity_id=version["screen_key"], entity_name=version["screen"],
            summary=f"Saved changes to '{version['screen']}': {edited} edited, {added} added, {deleted} deleted",
            meta={"screen_key": version["screen_key"], "screen_version_id": vid, "edited": edited, "added": added, "deleted": deleted},
        )
    return {"ok": True, "edited": edited, "added": added, "deleted": deleted, "missed": missed, "row_count": total, "screen_version_id": vid}
