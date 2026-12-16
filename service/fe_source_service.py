"""The ERP's own Angular form definitions (projects/<module>/public/formjson/<screen>.json) as a SECOND source of field facts.

PIE always wins. The form definition only fills what PIE leaves blank (max length, options, lookup picker, link field, label)
and adds visible, posted fields PIE does not have. Every use is reported as a gap so the PIE owner can complete PIE.
Stricter-wins rule for conflicts: the smaller max length is used for generation and "required" wins; PIE's value stays the
official one in the gap text. If the source cannot be read the merge returns PIE's fields untouched.
"""
import asyncio
import json
import logging
import os
import re
from pathlib import Path

from service import gap_record, option_plan

logger = logging.getLogger(__name__)

_memory: dict[tuple[str, str], dict | None] = {}


def stage2_enabled() -> bool:
    """STAGE2_ENABLED=false turns the whole second source off (Angular form merge and inferred parents): Generate then behaves as
    it did before Stage 2. Default: on."""
    return os.getenv("STAGE2_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def parse_formjson(text: str) -> dict:
    """Tolerant JSON: BOM and trailing commas (outside strings) are removed."""
    text = text.lstrip("\ufeff")
    out, in_str, esc, i = [], False, False, 0
    while i < len(text):
        c = text[i]
        if in_str:
            out.append(c)
            esc = (c == "\\") and not esc
            if c == '"' and not esc:
                in_str = False
        elif c == '"':
            in_str, esc = True, False
            out.append(c)
        elif c == ",":
            j = i + 1
            while j < len(text) and text[j] in " \t\r\n":
                j += 1
            if j < len(text) and text[j] in "}]":
                i += 1
                continue
            out.append(c)
        else:
            out.append(c)
        i += 1
    return json.loads("".join(out))


def _int(v):
    try:
        n = int(v)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def fe_infos(parsed: dict) -> list[dict]:
    """Top-level ObjectFields -> the field-info shape kms_catalog._field_info produces (camelCase)."""
    infos = []
    grid_columns = {_norm(g.get("value")) for f in parsed.get("ObjectFields") or [] for g in f.get("Grid") or []
                    if isinstance(g, dict) and g.get("value")}
    for order, f in enumerate(parsed.get("ObjectFields") or []):
        name = str(f.get("Name") or "").strip()
        if not name:
            continue
        label = str(f.get("Label") or "").strip().rstrip("*").strip()
        options = option_plan.clean_options([{"value": p.get("key"), "label": p.get("value")}
                                             for p in f.get("PickLists") or [] if isinstance(p, dict)])
        key_like = name.lower().endswith("id") and not label
        infos.append({
            "name": name, "label": label, "order": order, "required": bool(f.get("Required")),
            "maxLength": _int(f.get("MaxLength")), "options": options, "allowedValues": [o["label"] for o in options],
            "lookupSource": str(f.get("PicklistJSON") or "").strip(), "linkField": str(f.get("LinkId") or "").strip(),
            "typeForm": str(f.get("Type") or "").strip(), "primaryKey": key_like,
            "posted": f.get("PostData") is not False, "grid": bool(f.get("Grid")),
            "in_grid": _norm(name) in grid_columns,
            "default": f.get("DefaultValue"), "isKey": bool(f.get("isKeyField")),
            "visible": bool(label or f.get("PicklistJSON")),
        })
    return infos


def _gap(module, sid, sname, issue, detail, field=None, severity="warning", fix=""):
    return gap_record.make(module, sid, sname, issue, detail, field=field, severity=severity, source="fe",
                           suggested_fix=fix or "Please confirm in PIE.")


def merge_fields(pie: list[dict], fe: list[dict], module, screen_id, screen_name):
    """-> (merged infos, gaps). `pie` items are _field_info dicts; they are copied, never changed in place."""
    fe_by = {_norm(f["name"]): f for f in fe}
    seen, merged, gaps = set(), [], []
    for p in pie:
        item = dict(p)
        key = _norm(p["name"])
        seen.add(key)
        f = fe_by.get(key)
        used = False
        if f:
            def fill(attr, fe_value, what):
                nonlocal used
                if item.get(attr) in (None, "", [], {}) and fe_value not in (None, "", [], {}):
                    item[attr] = fe_value
                    used = True
                    gaps.append(_gap(module, screen_id, screen_name, "FILLED_FROM_FE",
                                     f"PIE lacks {what}; used {fe_value if not isinstance(fe_value, list) else len(fe_value)} from the Angular source.",
                                     p["name"], "info"))
            fill("maxLength", f["maxLength"], "max length")
            fill("label", f["label"], "label")
            fill("lookupSource", f["lookupSource"], "lookup source")
            fill("linkField", f["linkField"], "link field")
            if not item.get("options") and f["options"]:
                item["options"], item["allowedValues"] = f["options"], f["allowedValues"]
                used = True
                gaps.append(_gap(module, screen_id, screen_name, "FILLED_FROM_FE",
                                 f"PIE lacks the option list; used {len(f['options'])} option(s) from the Angular source.",
                                 p["name"], "info"))
            pm, fm = p.get("maxLength"), f["maxLength"]
            if pm and fm and pm != fm:
                item["maxLength"] = min(pm, fm)
                used = True
                gaps.append(_gap(module, screen_id, screen_name, "CONFLICT_PIE_FE",
                                 f"PIE max length {pm}, Angular source {fm}; the smaller ({min(pm, fm)}) is used for generation.",
                                 p["name"]))
            if f["required"] and not p.get("required"):
                item["required"] = True
                used = True
                gaps.append(_gap(module, screen_id, screen_name, "CONFLICT_PIE_FE",
                                 "PIE says optional, Angular source says required; treated as required.", p["name"]))
        item["source"] = "pie+fe" if used else "pie"
        merged.append(item)
    for f in fe:
        # A visible field is generated when it is posted, when it only DISPLAYS a posted ID (SkillName beside SkillId),
        # or when it is a column of the form's grid (the grid posts it).
        shows_posted_id = bool(f["lookupSource"] and f["linkField"]) or f["in_grid"]
        if _norm(f["name"]) in seen or f["primaryKey"] or not f["visible"] or f["grid"] or not (f["posted"] or shows_posted_id):
            continue
        if not f["label"] and not f["lookupSource"]:
            continue
        merged.append({
            "name": f["name"], "label": f["label"], "order": None, "visible": True, "storage": "", "ui": "",
            "typeForm": f["typeForm"], "typeBackend": "", "typeDb": "", "maxLength": f["maxLength"],
            "allowedValues": f["allowedValues"], "options": f["options"], "lookupSource": f["lookupSource"],
            "linkField": f["linkField"], "table": "", "column": "", "primaryKey": False, "fkTable": "", "fkColumn": "",
            "required": f["required"], "dataType": f["typeForm"].lower(), "source": "fe",
        })
        gaps.append(_gap(module, screen_id, screen_name, "IN_FRONTEND_NOT_IN_PIE",
                         "Visible, posted field of the Angular form that PIE does not hold; generated from the Angular source.",
                         f["name"]))
    return merged, gaps


def _local_root() -> Path | None:
    root = os.getenv("FE_SOURCE_LOCAL_DIR", "").strip()
    return Path(root) if root else None


def _candidate_stems(screen_name: str) -> list[str]:
    n = _norm(screen_name)
    out = [n]
    if n.startswith("wi") and len(n) > 4:
        out.append(n[2:])
    return out


def _read_text(module_code: str, stem: str) -> str | None:
    rel = f"projects/{module_code}/public/formjson/{stem}.json"
    local = _local_root()
    if local and (local / rel).is_file():
        return (local / rel).read_text(encoding="utf-8-sig")
    cache_dir = Path(os.getenv("FE_SOURCE_CACHE_DIR", ".cache/fe_source"))
    cached = cache_dir / rel
    try:
        from service.gitlab_service import get_gitlab_service
        text = get_gitlab_service().fetch_file(rel)
    except Exception as exc:  # noqa: BLE001 - never crash a run because GitLab is unreachable
        logger.warning("fe_source: GitLab unavailable for %s (%s)", rel, exc)
        text = None
        if cached.is_file():
            return cached.read_text(encoding="utf-8")
        return None
    if text is not None:
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(text, encoding="utf-8")
        except OSError:
            pass
    return text


async def load_infos(module_code: str, screen_name: str) -> list[dict] | None:
    key = (module_code.lower(), _norm(screen_name))
    if key in _memory:
        return _memory[key]
    infos = None
    for stem in _candidate_stems(screen_name):
        try:
            text = await asyncio.to_thread(_read_text, module_code.lower(), stem)
            if text:
                infos = fe_infos(parse_formjson(text))
                break
        except Exception as exc:  # noqa: BLE001
            logger.warning("fe_source: could not read %s/%s (%s)", module_code, stem, exc)
    _memory[key] = infos
    return infos


async def merge_for_screen(module_code, screen_id, screen_name, pie_infos):
    """-> (infos, gaps). Without a readable Angular source (or with STAGE2_ENABLED=false): (pie_infos, [])."""
    if not stage2_enabled():
        return pie_infos, []
    fe = await load_infos(module_code, screen_name)
    if not fe:
        gap_record.remember(screen_id, "fe_merge", [])
        return pie_infos, []
    merged, gaps = merge_fields(pie_infos, fe, module_code, screen_id, screen_name)
    gap_record.remember(screen_id, "fe_merge", gaps)
    return merged, gaps