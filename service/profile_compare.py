import asyncio
from collections import Counter

from service import profiles_service, run_store

MAX_ROWS = 2000
SAMPLE_ROWS = 5
TOP_VALUES = 8
_CURRENCY = ("currency", "curr")
_LANGUAGE = ("language", "lang", "locale")


def _filled(value) -> bool:
    return value is not None and str(value).strip() != ""


def _names(fields: list, words: tuple[str, ...]) -> list[str]:
    out = []
    for f in fields or []:
        name = f.get("field_name") if isinstance(f, dict) else None
        if name and any(w in name.lower() for w in words):
            out.append(name)
    return out


def _distinct(rows: list[dict], names: list[str]) -> list[dict]:
    counter: Counter = Counter()
    for r in rows:
        for n in names:
            v = r.get(n)
            if _filled(v):
                counter[str(v).strip()] += 1
    return [{"value": v, "count": c} for v, c in counter.most_common(TOP_VALUES)]


def _entity_fields(fields: list) -> list[str]:
    out = []
    for f in fields or []:
        if isinstance(f, dict) and f.get("field_name") and f.get("kind") == "name" and not f.get("fk_table"):
            out.append(f["field_name"])
    return out[:1]


def _stats(fields: list, rows: list[dict]) -> dict:
    names = [f.get("field_name") for f in fields or [] if isinstance(f, dict) and f.get("field_name")]
    if not names and rows:
        names = list(rows[0].keys())
    total = len(rows)
    fill = []
    for n in names:
        count = sum(1 for r in rows if _filled(r.get(n)))
        fill.append({"field": n, "filled": count, "rate": round(count / total, 4) if total else 0.0})
    option_fields = [f["field_name"] for f in fields or [] if isinstance(f, dict) and f.get("options") and f.get("field_name")]
    options = [
        {"field": n, "distinct": len({str(r.get(n)).strip() for r in rows if _filled(r.get(n))}), "values": _distinct(rows, [n])}
        for n in option_fields
    ]
    entity_names = _entity_fields(fields)
    entities = _distinct(rows, entity_names)
    entity_total = len({str(r.get(n)).strip() for r in rows for n in entity_names if _filled(r.get(n))})
    return {
        "fill": fill,
        "avg_fill": round(sum(x["rate"] for x in fill) / len(fill), 4) if fill else 0.0,
        "options": options,
        "currencies": _distinct(rows, _names(fields, _CURRENCY) or [n for n in names if any(w in n.lower() for w in _CURRENCY)]),
        "languages": _distinct(rows, _names(fields, _LANGUAGE) or [n for n in names if any(w in n.lower() for w in _LANGUAGE)]),
        "entities": entities,
        "entity_count": entity_total,
        "entity_field": entity_names[0] if entity_names else None,
    }


async def _screen_for_profile(profile: dict, screen: str) -> dict:
    base = {"profile_id": profile["id"], "profile_name": profile.get("name") or profile["id"], "found": False}
    pool = await run_store._profile_pool(profile["id"])
    if pool is None:
        return {**base, "note": "No database yet"}
    async with pool.acquire() as conn:
        key = await run_store._find_key(conn, screen)
        if key is None:
            return {**base, "note": "Screen has no data"}
        v = await conn.fetchrow("SELECT * FROM dd_screen_versions WHERE screen_key = $1 AND is_current LIMIT 1", key)
        if v is None:
            return {**base, "note": "Screen has no data"}
        versions = await conn.fetchval("SELECT COUNT(*) FROM dd_screen_versions WHERE screen_key = $1", key)
        data = await conn.fetch(
            "SELECT data FROM dd_rows WHERE screen_version_id = $1 ORDER BY row_index LIMIT $2", v["id"], MAX_ROWS
        )
    rows = [run_store._as_json(r["data"]) or {} for r in data]
    fields = run_store._as_json(v["fields"]) or []
    return {
        **base,
        "found": True,
        "screen": v["screen"],
        "screen_key": v["screen_key"],
        "module": v["module"],
        "version_no": v["version_no"],
        "versions": versions,
        "row_count": v["row_count"],
        "rows_analysed": len(rows),
        "status": v["status"],
        "apm_ready": bool(v["apm_ready"]),
        "stats": _stats(fields, rows),
        "columns": [f.get("field_name") for f in fields if isinstance(f, dict) and f.get("field_name")] or (list(rows[0].keys()) if rows else []),
        "sample_rows": rows[:SAMPLE_ROWS],
    }


async def _module_for_profile(profile: dict, module: str) -> dict:
    base = {"profile_id": profile["id"], "profile_name": profile.get("name") or profile["id"]}
    screens = await run_store.list_screens(profile["id"])
    wanted = module.strip().lower()
    mine = [s for s in screens if (s.get("module") or "").lower() == wanted or (s.get("kms_module") or "").lower() == wanted]
    return {
        **base,
        "screens": {
            (s["screen_key"]): {
                "screen": s["screen"], "screen_key": s["screen_key"], "row_count": s["row_count"],
                "version_no": s["version_no"], "versions": int(s["versions"]), "apm_ready": bool(s["apm_ready"]),
                "status": s["status"],
            }
            for s in mine
        },
        "screen_count": len(mine),
        "total_rows": sum(int(s["row_count"] or 0) for s in mine),
        "apm_ready": sum(1 for s in mine if s["apm_ready"]),
    }


async def _pick_profiles(ids: list[str] | None) -> list[dict]:
    profiles = [p for p in await profiles_service.list_profiles() if p.get("db_status") == "ready"]
    if ids:
        wanted = {i.strip() for i in ids if i.strip()}
        profiles = [p for p in profiles if p["id"] in wanted]
    return profiles


async def compare_screen(screen: str, ids: list[str] | None) -> dict:
    profiles = await _pick_profiles(ids)
    columns = await asyncio.gather(*[_screen_for_profile(p, screen) for p in profiles])
    found = [c for c in columns if c["found"]]
    label = found[0]["screen"] if found else screen
    return {"scope": "screen", "screen": label, "screen_key": found[0]["screen_key"] if found else screen, "profiles": columns}


async def compare_module(module: str, ids: list[str] | None) -> dict:
    profiles = await _pick_profiles(ids)
    columns = await asyncio.gather(*[_module_for_profile(p, module) for p in profiles])
    screens: dict[str, str] = {}
    for c in columns:
        for key, s in c["screens"].items():
            screens.setdefault(key, s["screen"])
    return {
        "scope": "module",
        "module": module,
        "screens": [{"screen_key": k, "screen": n} for k, n in sorted(screens.items(), key=lambda kv: kv[1].lower())],
        "profiles": columns,
    }