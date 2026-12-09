import asyncio
import logging
import os
import re
import time
from datetime import datetime

from Agents.apm_resolver_agent import resolve_apm_schema
from service import kms_catalog, module_names
from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

CHECK_CONCURRENCY = 6
REASON_MAX = 400

_UNREACHABLE = re.compile(r"no reachable schema|Could not fetch APM schema|could not be completed", re.I)
_UNREACHABLE_COUNT = re.compile(r"\((\d+) module\(s\) had no reachable schema\)")

_TABLE_READY = False
_jobs: dict[str, dict] = {}
_ALL = "*"


def _bare(module: str | None) -> str:
    """'<product>::projects' -> 'projects'. The catalog id and the bare KMS code both work."""
    return (module or "").strip().split("::")[-1].strip()


def enabled() -> bool:
    return os.getenv("APM_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


async def _ensure_table() -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ddpa_apm_readiness (
                screen_id   TEXT PRIMARY KEY,
                module      TEXT,
                screen_name TEXT,
                ready       BOOLEAN NOT NULL,
                reason      TEXT,
                apm_module  TEXT,
                endpoint    TEXT,
                schema_name TEXT,
                field_count INT,
                checked_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await conn.execute("ALTER TABLE ddpa_apm_readiness ADD COLUMN IF NOT EXISTS outcome TEXT")
    _TABLE_READY = True


def _screens(snapshot: dict, module: str | None) -> list[dict]:
    wanted = _bare(module).upper()
    out = []
    for f in snapshot["catalog"]["features"]:
        if f.get("generatable") is False:
            continue
        mod = str(f.get("moduleId") or "")
        if wanted and mod.upper() != wanted:
            continue
        out.append({"screen_id": f["id"], "module": mod, "screen_name": f.get("screenName") or f.get("name") or f["id"]})
    return out


async def _stored(module: str | None) -> dict[str, dict]:
    module = _bare(module) or None
    try:
        await _ensure_table()
        async with get_pool().acquire() as conn:
            if module:
                rows = await conn.fetch("SELECT * FROM ddpa_apm_readiness WHERE upper(module) = $1", module.upper())
            else:
                rows = await conn.fetch("SELECT * FROM ddpa_apm_readiness")
    except Exception:  # noqa: BLE001
        logger.exception("apm_readiness: could not read the stored results")
        return {}
    return {str(r["screen_id"]).upper(): dict(r) for r in rows}


def _classify(result: dict) -> tuple[str, str]:
    """(outcome, reason). outcome: ready | not_ready | unknown. Unknown = APM could not be reached for some or all modules, so
    "no Save endpoint" cannot be concluded."""
    if result.get("ok"):
        return "ready", ""
    error = str(result.get("error") or "No Save endpoint was found for this screen.")
    if not _UNREACHABLE.search(error):
        return "not_ready", error[:REASON_MAX]
    m = _UNREACHABLE_COUNT.search(error)
    if m:
        reason = f"APM could not be reached for {m.group(1)} module(s), so this screen may still be ready. Check it again when APM is back."
    else:
        reason = f"APM could not be reached, so this screen could not be checked. Check it again when APM is back. ({error[:200]})"
    return "unknown", reason[:REASON_MAX]


async def _save(entry: dict, result: dict, field_count: int) -> dict:
    outcome, reason = _classify(result)
    ready = outcome == "ready"
    row = {
        "screen_id": entry["screen_id"].upper(), "module": entry["module"], "screen_name": entry["screen_name"], "ready": ready,
        "outcome": outcome, "reason": reason, "apm_module": result.get("module"), "endpoint": result.get("endpoint_path"),
        "schema_name": result.get("schema_name"), "field_count": field_count, "checked_at": datetime.utcnow(),
    }
    try:
        await _ensure_table()
        async with get_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ddpa_apm_readiness (screen_id, module, screen_name, ready, outcome, reason, apm_module, endpoint, schema_name, field_count, checked_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,NOW())
                ON CONFLICT (screen_id) DO UPDATE SET module = EXCLUDED.module, screen_name = EXCLUDED.screen_name, ready = EXCLUDED.ready,
                    outcome = EXCLUDED.outcome, reason = EXCLUDED.reason, apm_module = EXCLUDED.apm_module, endpoint = EXCLUDED.endpoint,
                    schema_name = EXCLUDED.schema_name, field_count = EXCLUDED.field_count, checked_at = NOW()
                """,
                row["screen_id"], row["module"], row["screen_name"], ready, outcome, reason, row["apm_module"], row["endpoint"],
                row["schema_name"], field_count,
            )
    except Exception:  # noqa: BLE001
        logger.exception("apm_readiness: could not store the result of %s", entry["screen_id"])
    return row


async def check_screen(entry: dict, force: bool = False) -> dict:
    sid = entry["screen_id"]
    apm_module = module_names.apm_module_name(entry["module"])
    aliases = [sid.split("_", 1)[1]] if "_" in sid else [sid]
    hints: list[str] = []
    try:
        info = await kms_catalog.get_screen_fields(sid)
        hints = [f["name"] for f in (info.get("fields") or []) if isinstance(f, dict) and f.get("name")]
    except Exception:  # noqa: BLE001
        logger.warning("apm_readiness: no field names for %s, checking by name only", sid)
    try:
        result = await resolve_apm_schema(apm_module, entry["screen_name"], force_refresh=force, screen_aliases=aliases, field_hints=hints or None)
    except Exception as e:  # noqa: BLE001
        logger.exception("apm_readiness: check of %s crashed", sid)
        result = {"ok": False, "error": f"The check could not be completed: {e}"}
    return await _save(entry, result, len(hints))


def _iso(v) -> str | None:
    return v.isoformat() if isinstance(v, datetime) else None


def _status(stored: dict | None) -> str:
    if not stored:
        return "unchecked"
    if stored.get("outcome") == "unknown":
        return "unknown"
    return "ready" if stored["ready"] else "not_ready"


async def list_readiness(module: str | None = None) -> dict:
    module = _bare(module) or None
    snapshot = await kms_catalog.get_snapshot()
    screens = _screens(snapshot, module)
    stored = await _stored(module)
    items = []
    for s in screens:
        st = stored.get(s["screen_id"].upper())
        items.append({
            "screenId": s["screen_id"], "screenName": s["screen_name"], "module": s["module"],
            "status": _status(st), "reason": (st or {}).get("reason") or "", "apmModule": (st or {}).get("apm_module"),
            "endpoint": (st or {}).get("endpoint"), "checkedAt": _iso((st or {}).get("checked_at")),
        })
    items.sort(key=lambda x: (x["module"], x["screenName"].lower()))

    per_module: dict[str, dict] = {}
    for it in items:
        m = per_module.setdefault(it["module"], {"module": it["module"], "total": 0, "ready": 0, "notReady": 0, "unknown": 0, "unchecked": 0})
        m["total"] += 1
        m[{"ready": "ready", "not_ready": "notReady", "unknown": "unknown", "unchecked": "unchecked"}[it["status"]]] += 1

    job = _jobs.get((module or _ALL).upper())
    return {
        "enabled": enabled(),
        "module": module,
        "screens": items,
        "modules": sorted(per_module.values(), key=lambda m: m["module"]),
        "summary": {
            "total": len(items),
            "ready": sum(1 for i in items if i["status"] == "ready"),
            "notReady": sum(1 for i in items if i["status"] == "not_ready"),
            "unknown": sum(1 for i in items if i["status"] == "unknown"),
            "unchecked": sum(1 for i in items if i["status"] == "unchecked"),
        },
        "checking": {"running": bool(job and job["running"]), "done": job["done"] if job else 0, "total": job["total"] if job else 0,
                     "startedAt": job["started_at"] if job else None},
    }


async def _run_check(key: str, entries: list[dict], force: bool) -> None:
    job = _jobs[key]
    sem = asyncio.Semaphore(CHECK_CONCURRENCY)

    async def one(e: dict) -> None:
        async with sem:
            await check_screen(e, force)
            job["done"] += 1

    try:
        await asyncio.gather(*[one(e) for e in entries])
    except Exception:  # noqa: BLE001
        logger.exception("apm_readiness: the check of %s stopped early", key)
    finally:
        job["running"] = False


async def start_check(module: str | None, screen_id: str | None, force: bool, only_unchecked: bool) -> dict:
    """Starts the check in the background and returns at once. Poll list_readiness() for progress."""
    module = _bare(module) or None
    if not enabled():
        return {"started": False, "reason": "APM is switched off (APM_ENABLED=false), so nothing can be checked."}
    snapshot = await kms_catalog.get_snapshot()
    if screen_id:
        sid = screen_id.strip().upper()
        entries = [s for s in _screens(snapshot, None) if s["screen_id"].upper() == sid]
        if not entries:
            return {"started": False, "reason": f"'{screen_id}' is not a screen in KMS."}
        key = f"SCREEN:{sid}"
    else:
        entries = _screens(snapshot, module)
        key = (module or _ALL).upper()
    if only_unchecked:
        have = await _stored(module)
        entries = [e for e in entries if e["screen_id"].upper() not in have or have[e["screen_id"].upper()].get("outcome") == "unknown"]
    if not entries:
        return {"started": False, "reason": "Nothing to check."}
    if _jobs.get(key, {}).get("running"):
        return {"started": False, "reason": "A check is already running for this selection."}
    _jobs[key] = {"running": True, "done": 0, "total": len(entries), "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if screen_id:
        _jobs[(module or _ALL).upper()] = _jobs.get((module or _ALL).upper(), {"running": False, "done": 0, "total": 0, "started_at": None})
    asyncio.create_task(_run_check(key, entries, force))
    return {"started": True, "total": len(entries)}