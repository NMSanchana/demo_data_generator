import hashlib
import json
import re

from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from pydantic import BaseModel
from models import PlanPreviewRequest, PlanPreviewResponse
from service import export_service, profile_compare, plan_preview, profile_dbs_service, profiles_service, profile_db, run_store

router = APIRouter(prefix="/api/v1/store", tags=["profiles"])


def _slug(text: str, fallback: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text or "").strip("_") or fallback


def _bundle_response(bundle: dict, base_name: str, fmt: str | None = None) -> Response:
    try:
        kind = export_service.normalise_format(fmt)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    body, media_type, ext = export_service.render(jsonable_encoder(bundle), kind)
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{base_name}.{ext}"',
            "X-Bundle-SHA256": hashlib.sha256(body).hexdigest(),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Bundle-SHA256",
        },
    )


async def _require_profile(profile_id: str) -> dict:
    profile = await profiles_service.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    return profile


@router.get("/GetProfiles")
async def get_profiles():
    return await profiles_service.list_profiles()


@router.post("/SaveProfile")
async def save_profile(body: dict):
    return await profiles_service.upsert_profile(body)


@router.delete("/DeleteProfile/{profile_id}")
async def remove_profile(profile_id: str):
    try:
        ok = await profiles_service.delete_profile(profile_id)
    except profiles_service.ProfileDatabaseError as e:
        # the database could not be dropped: the profile is still there, so the user can retry
        raise HTTPException(status_code=500, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail="Profile not found")
    return {"ok": True}


@router.get("/GetProfileDbs")
async def get_profile_dbs():
    """Every profile's database with its totals (screens with data, rows, last generation): the Profile DBs page."""
    return await profile_dbs_service.list_profile_dbs()


@router.get("/GetProfileDb/{profile_id}")
async def get_profile_db(profile_id: str):
    p = await profiles_service.get_profile(profile_id)
    if not p:
        raise HTTPException(status_code=404, detail="Profile not found")
    return {k: p.get(k) for k in ("id", "db_name", "db_status", "db_error", "db_created_at", "current_version")}


@router.post("/CreateProfileDb/{profile_id}")
async def create_profile_db(profile_id: str):
    """Retry button: (re)create and migrate the profile's database. Safe to call on a healthy one."""
    if not await profiles_service.get_profile(profile_id):
        raise HTTPException(status_code=404, detail="Profile not found")
    return await profile_db.ensure_profile_db(profile_id)


class RenameProfileDbRequest(BaseModel):
    name: str


@router.get("/SuggestProfileDbName/{profile_id}")
async def suggest_profile_db_name(profile_id: str):
    """The clean name this profile's database should have (ddp_<profile name>, _2 ... only if taken): pre-fills the rename dialog."""
    await _require_profile(profile_id)
    return {"db_name": await profile_db.suggest_free_name(profile_id)}


@router.post("/RenameProfileDb/{profile_id}")
async def rename_profile_db(profile_id: str, body: RenameProfileDbRequest):
    """Rename the profile's PostgreSQL database in place (nothing is copied). Refused while it is being generated."""
    try:
        return await profiles_service.rename_profile_db(profile_id, body.name)
    except profiles_service.DatabaseRenameError as e:
        raise HTTPException(status_code=e.status, detail=str(e))


@router.get("/GetProfileRuns/{profile_id}")
async def get_profile_runs(profile_id: str):
    """The generation events of this profile (#1, #2, ...), newest first. (Versions are per screen: see GetScreenVersions.)"""
    return await run_store.list_runs(profile_id)


@router.get("/GetRunBundle/{profile_id}/{run_id}")
async def get_run_bundle(profile_id: str, run_id: int, format: str = Query("json")):
    """Download what ONE generation event stored (the screens it touched and the rows it added) as a JSON, Excel, PDF or CSV file."""
    bundle = await run_store.get_bundle(profile_id, run_id)
    if bundle is None:
        raise HTTPException(status_code=404, detail="Generation not found")
    return _bundle_response(bundle, f"{_slug(profile_id, 'profile')}-run{bundle['version']['version_no']}", format)


# ── the profile page: what data a profile has ────────────────────────────────

@router.get("/GetProfileOverview/{profile_id}")
async def get_profile_overview(profile_id: str):
    """Totals of the profile's current data, its latest generation and the rows per module."""
    overview = await run_store.profile_overview(profile_id)
    if overview is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    return overview


@router.get("/GetProfileScreens/{profile_id}")
async def get_profile_screens(profile_id: str):
    """The profile's current data: one entry per screen (its current version, row count, number of versions)."""
    await _require_profile(profile_id)
    return await run_store.list_screens(profile_id)


@router.get("/GetScreenVersions/{profile_id}")
async def get_screen_versions(profile_id: str, screen: str = Query(..., min_length=1, description="screen_key, screen id or screen name")):
    """Every version of one screen, newest first."""
    await _require_profile(profile_id)
    return await run_store.list_screen_versions(profile_id, screen)


@router.get("/GetScreenRows/{profile_id}/{screen_version_id}")
async def get_screen_rows(
    profile_id: str,
    screen_version_id: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    q: str | None = None,
    scope: str | None = Query(None, pattern="^(all|existing|new)$", description="new = rows the latest 'add rows' added"),
    only_run_id: int | None = None,
    push: str | None = Query(None, pattern="^(all|saved|failed|new|unsaved)$", description="saved / failed / new (never pushed) / unsaved (not saved in APM)"),
):
    """One page of a screen version's rows (search with q). Each row says whether it is new (is_new) and whether it was pushed to APM."""
    await _require_profile(profile_id)
    page = await run_store.get_rows(profile_id, screen_version_id, offset, limit, q, only_run_id=only_run_id, scope=scope, push=push)
    if page is None:
        raise HTTPException(status_code=404, detail="Version not found")
    return page


@router.post("/SetCurrentScreenVersion")
async def set_current_screen_version(body: dict):
    """Restore an older version of a screen as its current version. Body: {profile_id, screen, version_no}."""
    profile_id, screen, version_no = body.get("profile_id"), body.get("screen"), body.get("version_no")
    if not profile_id or not screen or not isinstance(version_no, int):
        raise HTTPException(status_code=422, detail="profile_id, screen and version_no are required")
    await _require_profile(profile_id)
    result = await run_store.set_current_version(profile_id, screen, version_no)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("error") or "Version not found")
    return result


@router.post("/DeleteScreenVersion")
async def delete_screen_version(body: dict):
    """Delete ONE version of a screen and its rows. Body: {profile_id, screen, version_no}."""
    profile_id, screen, version_no = body.get("profile_id"), body.get("screen"), body.get("version_no")
    if not profile_id or not screen or not isinstance(version_no, int):
        raise HTTPException(status_code=422, detail="profile_id, screen and version_no are required")
    await _require_profile(profile_id)
    result = await run_store.delete_screen_version(profile_id, screen, version_no)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("error") or "Version not found")
    return result


@router.post("/DeleteScreenVersions")
async def delete_screen_versions(body: dict):
    """Delete EVERY version of a screen (all its generated data in this profile). Body: {profile_id, screen}."""
    profile_id, screen = body.get("profile_id"), body.get("screen")
    if not profile_id or not screen:
        raise HTTPException(status_code=422, detail="profile_id and screen are required")
    await _require_profile(profile_id)
    result = await run_store.delete_screen_versions(profile_id, screen)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("error") or "Screen not found")
    return result


@router.post("/ClearProfileData")
async def clear_profile_data(body: dict):
    """Delete ALL generated data of a profile (every screen, every version). Body: {profile_id}."""
    profile_id = body.get("profile_id")
    if not profile_id:
        raise HTTPException(status_code=422, detail="profile_id is required")
    await _require_profile(profile_id)
    result = await run_store.clear_profile_data(profile_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("error") or "Profile database not found")
    return result


@router.get("/GetCurrentBundle/{profile_id}")
async def get_current_bundle(profile_id: str, format: str = Query("json")):
    """Download the profile's current data (the current version of every screen, all rows) as a JSON, Excel, PDF or CSV file."""
    await _require_profile(profile_id)
    bundle = await run_store.get_current_bundle(profile_id)
    if bundle is None:
        raise HTTPException(status_code=404, detail="This profile has no database yet")
    return _bundle_response(bundle, f"{_slug(profile_id, 'profile')}-current", format)


@router.get("/GetScreenVersionBundle/{profile_id}/{screen_version_id}")
async def get_screen_version_bundle(profile_id: str, screen_version_id: int, format: str = Query("json")):
    """Download one version of one screen (all its rows) as a JSON, Excel, PDF or CSV file."""
    await _require_profile(profile_id)
    bundle = await run_store.get_screen_version_bundle(profile_id, screen_version_id)
    if bundle is None:
        raise HTTPException(status_code=404, detail="Version not found")
    entry = bundle["screens"][0]
    return _bundle_response(bundle, f"{_slug(profile_id, 'profile')}-{_slug(entry['screen'], 'screen')}-v{entry['version_no']}", format)


@router.get("/CompareProfiles")
async def compare_profiles(screen_id: str | None = Query(None), module: str | None = Query(None), profiles: str | None = Query(None)):
    ids = [p for p in (profiles or "").split(",") if p.strip()] or None
    if screen_id and screen_id.strip():
        return await profile_compare.compare_screen(screen_id.strip(), ids)
    if module and module.strip():
        return await profile_compare.compare_module(module.strip(), ids)
    raise HTTPException(status_code=400, detail="Give either screen_id or module")


MAX_ROWS_PER_CALL = 5000


def _row_list(value, name: str) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
        raise HTTPException(status_code=422, detail=f"{name} must be a list of rows")
    if len(value) > MAX_ROWS_PER_CALL:
        raise HTTPException(status_code=400, detail=f"At most {MAX_ROWS_PER_CALL} rows per request")
    return value


def _check(result: dict) -> dict:
    if not result.get("ok"):
        raise HTTPException(status_code=int(result.get("status") or 400), detail=result.get("error") or "Not saved")
    return result


@router.post("/AddScreenRows")
async def add_screen_rows(body: dict):
    profile_id, version_id = body.get("profile_id"), body.get("screen_version_id")
    rows = _row_list(body.get("rows"), "rows")
    if not profile_id or not isinstance(version_id, int) or not rows:
        raise HTTPException(status_code=422, detail="profile_id, screen_version_id and rows are required")
    await _require_profile(profile_id)
    after = body.get("after_row_id")
    return _check(await run_store.add_rows(profile_id, version_id, rows, after if isinstance(after, int) else None))


@router.post("/SaveScreenRow")
async def save_screen_row(body: dict):
    profile_id, row_id, data = body.get("profile_id"), body.get("row_id"), body.get("data")
    if not profile_id or not isinstance(row_id, int) or not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="profile_id, row_id and data are required")
    await _require_profile(profile_id)
    return _check(await run_store.update_row(profile_id, row_id, data))


@router.post("/DeleteScreenRows")
async def delete_screen_rows(body: dict):
    profile_id, row_ids = body.get("profile_id"), body.get("row_ids")
    if not profile_id or not isinstance(row_ids, list) or not row_ids or not all(isinstance(i, int) for i in row_ids):
        raise HTTPException(status_code=422, detail="profile_id and row_ids are required")
    if len(row_ids) > MAX_ROWS_PER_CALL:
        raise HTTPException(status_code=400, detail=f"At most {MAX_ROWS_PER_CALL} rows per request")
    await _require_profile(profile_id)
    return _check(await run_store.delete_rows(profile_id, row_ids))


@router.post("/SyncGeneratorRows")
async def sync_generator_rows(body: dict):
    profile_id, screen = body.get("profile_id"), body.get("screen")
    if not profile_id or not screen:
        raise HTTPException(status_code=422, detail="profile_id and screen are required")
    edits = _row_list(body.get("edits"), "edits")
    if not all(isinstance(e.get("original"), dict) and isinstance(e.get("data"), dict) for e in edits):
        raise HTTPException(status_code=422, detail="every edit needs original and data")
    adds = _row_list(body.get("adds"), "adds")
    deletes = _row_list(body.get("deletes"), "deletes")
    await _require_profile(profile_id)
    return _check(await run_store.apply_generator_changes(profile_id, body.get("screen_id"), screen, edits, adds, deletes))


@router.get("/GetRules")
async def get_rules():
    return await profiles_service.list_rules()


@router.post("/SaveRule")
async def save_rule(body: dict):
    return await profiles_service.upsert_rule(body)


def _context(raw: str | None) -> dict | None:
    """Optional readable names the frontend sends along (JSON in a query parameter); anything unreadable is ignored."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


@router.delete("/DeleteRule/{rule_id}")
async def remove_rule(rule_id: str, context: str | None = None):
    ok = await profiles_service.delete_rule(rule_id, _context(context))
    if not ok:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"ok": True}


MAX_BULK = 5000


@router.post("/SaveRulesBulk")
async def save_rules_bulk(body: dict):
    rules = body.get("rules") or []
    if len(rules) > MAX_BULK:
        raise HTTPException(status_code=400, detail=f"At most {MAX_BULK} rules per request")
    for r in rules:
        if r.get("applicability") not in ("critical", "optional", "not_applicable"):
            raise HTTPException(status_code=400, detail=f"Invalid applicability: {r.get('applicability')!r}")
    return {"saved": await profiles_service.upsert_rules_bulk(rules, body.get("context"))}


@router.post("/DeleteRulesBulk")
async def delete_rules_bulk(body: dict):
    ids = body.get("ids") or []
    if len(ids) > MAX_BULK:
        raise HTTPException(status_code=400, detail=f"At most {MAX_BULK} ids per request")
    return {"deleted": await profiles_service.delete_rules_bulk(ids, body.get("context"))}


@router.post("/GetPlanPreview", response_model=PlanPreviewResponse)
async def get_plan_preview(body: PlanPreviewRequest):
    """What Generate will do to each screen of this profile, before generating: 'currently v2, 120 rows -> will
    create v3', 'will add rows to v2 (120 -> 170)' or 'no data yet -> will create v1'. Nothing is generated or written."""
    return await plan_preview.build_preview(body)