"""
Coverage: how many of the screens KMS knows have generated data in the profile databases.

Nothing is stored separately. Every profile database already records each generated screen (its CURRENT version with
rows, see run_store.stored_screen_info), so coverage is counted live from that and from the KMS catalog:

  * only screens that CAN be generated count (report screens have no data and are listed apart);
  * a screen is covered by a profile when that profile's current version of it has rows;
  * a screen is covered overall when ANY profile covers it;
  * a screen is matched by its KMS screen id or any of its alias ids (upper case, like the profile database keys).

Profile databases are read a few at a time, and the result is cached for a short time so the Features and Coverage
pages can both ask for it without reading every database twice.
"""

import asyncio
import logging
import time

from service import kms_catalog as kc
from service import profiles_service, run_store

logger = logging.getLogger(__name__)

_CONCURRENCY = 4
_CACHE_SECONDS = 30
_cache: tuple[float, list[dict], list[tuple[dict, dict]]] | None = None
_lock = asyncio.Lock()


async def _read_profiles() -> list[tuple[dict, dict]]:
    """[(profile, {SCREEN_ID: {version_no, row_count}})] -- a profile whose database is not ready has no screens."""
    profiles = await profiles_service.list_profiles()
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def one(p: dict) -> tuple[dict, dict]:
        if p.get("db_status") != "ready":
            return p, {}
        async with gate:
            return p, await run_store.stored_screen_info(p["id"])

    return list(await asyncio.gather(*(one(p) for p in profiles)))


async def _load(force: bool) -> tuple[list[dict], list[tuple[dict, dict]]]:
    global _cache
    now = time.time()
    if _cache and not force and now - _cache[0] < _CACHE_SECONDS:
        return _cache[1], _cache[2]
    async with _lock:
        now = time.time()
        if _cache and not force and now - _cache[0] < _CACHE_SECONDS:
            return _cache[1], _cache[2]
        snap = await kc.get_snapshot(force=force)
        features = snap["catalog"]["features"]
        stored = await _read_profiles()
        _cache = (time.time(), features, stored)
        return features, stored


def _ids(feature: dict) -> list[str]:
    ids = [str(feature.get("screenId") or feature.get("id") or "").upper()]
    ids += [str(a).upper() for a in (feature.get("aliasScreenIds") or [])]
    return [i for i in ids if i]


def _hit(feature: dict, info: dict) -> dict | None:
    for i in _ids(feature):
        if i in info:
            return info[i]
    return None


async def get_coverage(force: bool = False) -> dict:
    features, stored = await _load(force)
    modules: dict[str, dict] = {}
    for f in features:
        code = f.get("moduleId") or "unassigned"
        m = modules.setdefault(code, {
            "module": code, "name": f.get("moduleName") or code, "total": 0, "reports": 0,
            "covered": 0, "rows": 0, "byProfile": {p["id"]: 0 for p, _ in stored},
        })
        if f.get("generatable") is False:
            m["reports"] += 1
            continue
        m["total"] += 1
        covered = False
        for p, info in stored:
            hit = _hit(f, info)
            if hit:
                covered = True
                m["byProfile"][p["id"]] += 1
                m["rows"] += int(hit.get("row_count") or 0)
        if covered:
            m["covered"] += 1

    mod_list = sorted(modules.values(), key=lambda x: x["name"].lower())
    total = sum(m["total"] for m in mod_list)
    covered = sum(m["covered"] for m in mod_list)
    return {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "totals": {
            "modules": len(mod_list), "screens": total, "covered": covered, "notCovered": total - covered,
            "reports": sum(m["reports"] for m in mod_list), "rows": sum(m["rows"] for m in mod_list),
        },
        "profiles": [
            {"id": p["id"], "name": p.get("name"), "status": p.get("db_status"),
             "screensWithData": len(info), "rows": sum(int(v.get("row_count") or 0) for v in info.values())}
            for p, info in stored
        ],
        "modules": mod_list,
    }


async def get_module_coverage(module: str, force: bool = False) -> dict | None:
    """Every screen of one module with the profiles that hold data for it (None when KMS has no such module)."""
    features, stored = await _load(force)
    code = module.lower()
    mine = [f for f in features if (f.get("moduleId") or "").lower() == code]
    if not mine:
        return None
    screens = []
    for f in mine:
        covered_in = []
        for p, info in stored:
            hit = _hit(f, info)
            if hit:
                covered_in.append({
                    "profileId": p["id"], "profileName": p.get("name"),
                    "version": hit.get("version_no"), "rows": int(hit.get("row_count") or 0),
                })
        screens.append({
            "screenId": f.get("screenId") or f.get("id"), "name": f.get("name"), "category": f.get("category") or "",
            "readiness": f.get("readiness") or "UNKNOWN", "generatable": f.get("generatable") is not False,
            "coveredIn": covered_in,
        })
    screens.sort(key=lambda s: (not s["generatable"], bool(s["coveredIn"]), (s["name"] or "").lower()))
    return {"module": code, "name": mine[0].get("moduleName") or code, "screens": screens}