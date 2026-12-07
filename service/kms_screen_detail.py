"""
Full detail of ONE screen (and the overview of ONE module) from KMS / PIE.

The catalog endpoint (/kms/catalog) stays light. This file is only used when someone opens a
screen or a module, so it can read everything PIE holds for it:

  UsageFeature      identity, readiness, claims, evidence trail, aliases, migration gaps
  FieldKnowledge    one point per field (types, validations, DB column / FK, endpoints, usage, AI explanation)
  SectionKnowledge  the form's sections and which fields are mandatory
  Workflow          observed API interaction points
  BusinessValue     users, benefits, use cases, industries
  HowTo / FAQ / MarketingCopy
  Functionality / Feature / BusinessSummary / BusinessRule / Process / Configuration / Document
                    (kept as "notes"; many are one-line filler)

Some points are stored under an ALIAS screen id (e.g. HRMS_CASTECATEGORY for HRMS_CASTE_CATEGORY),
so every query uses the main id plus all of its aliases.

Nothing is invented: a value PIE does not hold comes back empty ("" / [] / None) and the page shows
"not recorded".
"""

import asyncio
import json
import logging
import re
import time
from typing import Any

import httpx

from service import kms_catalog as kc

logger = logging.getLogger(__name__)

_CACHE_SECONDS = 300
_screen_cache: dict[str, tuple[float, dict]] = {}
_module_cache: dict[str, tuple[float, dict]] = {}

# Keys asked from Qdrant (payload-only, no vectors).
_FEATURE_KEYS = [
    "knowledge_id", "title", "content", "product", "module", "functionality", "capability", "capability_basis",
    "capability_needs_review", "feature", "screen_id", "screen_name", "category", "readiness", "confidence",
    "review_required", "knowledge_review_required", "publication_status", "generation_method", "claim_type",
    "source_types", "knowledge_version", "generated_at", "verified_claims", "review_claims", "ai_summary",
    "evidence", "evidence_ids", "migration_gaps", "alias_screen_ids",
]
_FIELD_KEYS = [
    "knowledge_id", "screen_id", "field_name", "field_label", "field", "confidence", "review_required",
    "generation_method",
]
_OTHER_KEYS = [
    "knowledge_id", "knowledge_type", "title", "content", "screen_id", "confidence", "review_required",
    "generation_method", "claim_type",
]
_MODULE_KEYS = [
    "knowledge_id", "title", "content", "module", "functionality", "statistics", "capabilities", "confidence",
    "review_required", "generation_method", "claim_type", "source_types", "knowledge_version", "generated_at",
]
_CAP_KEYS = [
    "knowledge_id", "module", "capability", "content", "features", "ready_features", "capability_basis",
    "capability_needs_review",
]

_HTTP_RE = re.compile(r"^(GET|POST|PUT|DELETE|PATCH)\s+(\S+)", re.I)
_TABLE_ACCESS_RE = re.compile(r"^(?:\w+\.)?(\w+)\s*\((read|write)[^)]*\)\s*$", re.I)


# ----------------------------------------------------------------------
# tiny helpers
# ----------------------------------------------------------------------

def _d(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _l(v: Any) -> list:
    return v if isinstance(v, list) else []


def _str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float, bool)):
        return str(v)
    try:
        return json.dumps(v, ensure_ascii=False)
    except Exception:
        return str(v)


def _num(v: Any) -> float | int | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _strs(v: Any) -> list[str]:
    return [s for s in (_str(x) for x in _l(v)) if s]


async def _read(flt: dict, include: list[str]) -> list[dict]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        return await kc._scroll(client, flt, include)


def _meta(p: dict) -> dict:
    return {
        "knowledgeId": _str(p.get("knowledge_id")),
        "confidence": _num(p.get("confidence")),
        "reviewRequired": bool(p.get("review_required")),
        "generationMethod": _str(p.get("generation_method")),
        "claimType": _str(p.get("claim_type")),
    }


def _marked(content: str, markers: list[str]) -> tuple[str, dict[str, str]]:
    """Split 'intro. Users: a. Benefits: b' on the given markers -> (intro, {marker: text})."""
    pos = sorted((content.find(m), m) for m in markers if content.find(m) >= 0)
    head = content[: pos[0][0]] if pos else content
    out: dict[str, str] = {}
    for n, (i, m) in enumerate(pos):
        end = pos[n + 1][0] if n + 1 < len(pos) else len(content)
        out[m] = content[i + len(m): end].strip()
    return head.strip(), out


def _bullets(text: str) -> list[str]:
    parts = re.split(r"(?:^|\s)-\s+", text or "")
    return [p.strip().rstrip(".").strip() for p in parts if p.strip()]


def _industries(text: str) -> list[dict]:
    out = []
    for m in re.finditer(r"\s*([^;()][^;]*?)\s*\((.*?)\)\.?\s*(?:;|$)", text or ""):
        out.append({"name": m.group(1).strip(), "reason": m.group(2).strip().rstrip(".")})
    if not out and (text or "").strip():
        out = [{"name": text.strip(), "reason": ""}]
    return out


# ----------------------------------------------------------------------
# fields
# ----------------------------------------------------------------------

def _option_text(o: Any) -> str:
    if isinstance(o, dict):
        label = o.get("label") or o.get("name") or o.get("text") or o.get("value")
        code = o.get("code") or o.get("value") or o.get("id")
        if label and code and str(label) != str(code):
            return f"{label} ({code})"
        return _str(label or code)
    return _str(o)


def _validation(v: Any) -> dict:
    if isinstance(v, dict):
        return {"rule": _str(v.get("rule")), "layer": _str(v.get("layer")), "source": _str(v.get("source"))}
    return {"rule": _str(v), "layer": "", "source": ""}


def _dependency(v: Any) -> dict:
    if isinstance(v, dict):
        return {"kind": _str(v.get("kind")), "fields": _strs(v.get("fields")), "detail": _str(v.get("detail"))}
    return {"kind": "", "fields": [], "detail": _str(v)}


def _ref(v: Any) -> dict:
    d = _d(v)
    return {"source": _str(d.get("source")), "line": _int(d.get("line")), "fact": _str(d.get("fact"))}


def _endpoint(v: Any) -> dict:
    d = _d(v)
    return {"method": _str(d.get("method")).upper(), "route": _str(d.get("route")), "file": _str(d.get("file"))}


def _shape_field(p: dict) -> dict:
    f = _d(p.get("field"))
    db = _d(f.get("database"))
    ftype = f.get("type") if isinstance(f.get("type"), dict) else {"form": _str(f.get("type"))}
    mand = _d(f.get("mandatory"))
    maxlen = _d(f.get("maxLength"))
    be = _d(f.get("backend"))
    fe = _d(f.get("frontend"))
    usage = _d(f.get("usage"))
    expl = _d(f.get("explanation"))
    fk = _d(db.get("foreignKey"))
    shown = _d(db.get("lookupDisplay"))
    allowed_raw = [_option_text(o) for o in _l(f.get("allowedValues"))]
    allowed = [a for a in allowed_raw if a and a.lower() != "please select"]
    name = _str(p.get("field_name")) or _str(f.get("fieldName"))
    refs = [_ref(r) for r in _l(usage.get("frontendReferences"))]
    used_screens = _strs(usage.get("screens"))

    return {
        "id": _str(p.get("knowledge_id")),
        "name": name,
        "label": _str(f.get("label")) or _str(p.get("field_label")),
        "order": _int(f.get("order")),
        "section": _str(f.get("section")),
        "page": _str(f.get("page")),
        "visible": f.get("visibleOnScreen") if isinstance(f.get("visibleOnScreen"), bool) else None,
        "system": kc._is_system_field(name),
        "inGenerator": False,
        "type": {
            "form": _str(ftype.get("form")), "ui": _str(ftype.get("ui")),
            "backend": _str(ftype.get("backend")), "database": _str(ftype.get("database")),
        },
        "maxLength": {"form": _int(maxlen.get("form")), "database": _int(maxlen.get("database"))},
        "defaultValue": f.get("defaultValue"),
        "mandatory": {
            "required": bool(mand.get("required")),
            "conditional": mand.get("conditional"),
            "backendValidated": bool(mand.get("backendValidated")),
            "databaseNotNull": bool(mand.get("databaseNotNull")),
        },
        "allowedValues": allowed[:40],
        "allowedValuesTotal": len(allowed),
        "validations": [_validation(v) for v in _l(f.get("validations"))],
        "messages": [m for m in (_str(x) for x in _l(f.get("messages"))) if m],
        "dependencies": [_dependency(v) for v in _l(f.get("dependencies"))],
        "calculation": _str(f.get("calculation")),
        "lookup": _d(f.get("lookup")),
        "database": {
            "table": kc._norm_table(db.get("table")),
            "column": _str(db.get("column")),
            "dataType": _str(db.get("dataType")),
            "nullable": db.get("nullable") if isinstance(db.get("nullable"), bool) else None,
            "primaryKey": db.get("primaryKey") is True,
            "storage": _str(db.get("storage")),
            "foreignKey": {"table": kc._norm_table(fk.get("table")), "column": _str(fk.get("column"))} if fk.get("table") else None,
            "lookupDisplay": {"table": kc._norm_table(shown.get("table")), "column": _str(shown.get("column"))} if shown.get("table") else None,
            "childTable": _str(db.get("childTable")),
        },
        "backend": {
            "dto": _str(be.get("dto")), "dtoFile": _str(be.get("dtoFile")), "dtoLine": _int(be.get("dtoLine")),
            "queries": _strs(be.get("queries")),
            "endpoints": [_endpoint(e) for e in _l(be.get("endpoints"))],
        },
        "frontend": {
            "component": _str(fe.get("component")), "control": _str(fe.get("control")),
            "formDefinition": _str(fe.get("formDefinition")),
        },
        "relatedMasters": _strs(f.get("relatedMasters")),
        "usage": {
            "screens": used_screens[:25], "screenCount": len(used_screens),
            "reports": _strs(usage.get("reports"))[:25],
            "frontendReferences": refs[:6], "frontendReferenceCount": len(refs),
        },
        "evidence": [_ref(e) for e in _l(f.get("evidence"))][:8],
        "explanation": {
            "purpose": _str(expl.get("purpose")), "businessMeaning": _str(expl.get("businessMeaning")),
            "businessUsage": _str(expl.get("businessUsage")), "transactionImpact": _str(expl.get("transactionImpact")),
            "example": _str(expl.get("example")), "businessRules": _str(expl.get("businessRules")),
            "confidence": _str(expl.get("confidence")), "basis": _str(expl.get("basis")),
            "reviewNote": _str(expl.get("reviewNote")),
        },
        "duplicateDefinition": _str(f.get("duplicateDefinition")),
        "generationMethod": _str(p.get("generation_method")),
        "confidence": _num(p.get("confidence")),
        "reviewRequired": bool(p.get("review_required")),
    }


def _tables(fields: list[dict]) -> list[dict]:
    t: dict[str, dict] = {}
    for f in fields:
        db = f["database"]
        name = db["table"]
        if not name:
            continue
        e = t.setdefault(name, {"table": name, "columns": 0, "primaryKey": [], "foreignKeys": []})
        e["columns"] += 1
        if db["primaryKey"] and db["column"]:
            e["primaryKey"].append(db["column"])
        fk = db["foreignKey"]
        if fk:
            e["foreignKeys"].append({"column": db["column"], "refTable": fk["table"], "refColumn": fk["column"]})
    out = sorted(t.values(), key=lambda x: (not x["primaryKey"], -x["columns"], x["table"]))
    return out


# ----------------------------------------------------------------------
# sections / guide texts
# ----------------------------------------------------------------------

def _parse_section(p: dict) -> dict:
    title = _str(p.get("title"))
    content = _str(p.get("content"))
    name = title.split(" section: ", 1)[1] if " section: " in title else title
    fields: list[dict] = []
    mandatory: list[str] = []
    stored = ""
    m = re.search(r":\s*(\d+) fields:\s*(.*)$", content, re.S)
    if m:
        body = m.group(2)
        ms = re.search(r"\.?\s*Stored in:\s*(.*?)\.?\s*$", body, re.S)
        if ms:
            stored = ms.group(1).strip()
            body = body[: ms.start()]
        mm = re.search(r"\.?\s*Mandatory:\s*(.*?)\.?\s*$", body, re.S)
        if mm:
            mandatory = [x.strip() for x in mm.group(1).split(",") if x.strip()]
            body = body[: mm.start()]
        for item in [i.strip() for i in body.strip().rstrip(".").split(";") if i.strip()]:
            im = re.match(r"^(.*)\s\(([^()]*(?:\([^()]*\)[^()]*)*)\)$", item)
            if im:
                desc = im.group(2).strip()
                req = desc.endswith(", mandatory") or desc == "mandatory"
                control = re.sub(r",?\s*mandatory$", "", desc).strip()
                fields.append({"label": im.group(1).strip(), "control": control, "mandatory": req})
            else:
                fields.append({"label": item, "control": "", "mandatory": False})
    return {"name": name or "main form", "fields": fields, "mandatory": mandatory, "storedIn": stored,
            "content": content, "knowledgeId": _str(p.get("knowledge_id"))}


def _parse_faq(p: dict) -> dict:
    c = _str(p.get("content"))
    m = re.match(r"^Q:\s*(.*?)\s*A:\s*(.*)$", c, re.S)
    q, a = (m.group(1).strip(), m.group(2).strip()) if m else (_str(p.get("title")), c)
    return {"q": q, "a": a, "knowledgeId": _str(p.get("knowledge_id")), **_meta(p)}


def _faq_order(f: dict) -> int:
    m = re.search(r"-(\d+)$", f["knowledgeId"])
    return int(m.group(1)) if m else 999


def _parse_business_value(p: dict) -> dict:
    c = _str(p.get("content"))
    head, parts = _marked(c, ["Users:", "Benefits:", "Use cases:", "Possible industries (recommendation):"])
    users = [u.strip().rstrip(".") for u in parts.get("Users:", "").split(",") if u.strip()]
    return {
        "summary": head, "users": users, "benefits": _bullets(parts.get("Benefits:", "")),
        "useCases": _bullets(parts.get("Use cases:", "")),
        "industries": _industries(parts.get("Possible industries (recommendation):", "")),
        "content": c, **_meta(p),
    }


def _parse_how_to(p: dict) -> dict:
    c = _str(p.get("content"))
    steps = [re.sub(r"^\d+\.\s*", "", s).strip() for s in re.split(r"\s*(?=\b\d+\.\s)", c) if s.strip()]
    return {"title": _str(p.get("title")), "steps": steps, "content": c, **_meta(p)}


def _text_block(p: dict) -> dict:
    return {"title": _str(p.get("title")), "content": _str(p.get("content")), "screenId": _str(p.get("screen_id")),
            **_meta(p)}


# ----------------------------------------------------------------------
# relationships (from the cached KMS snapshot)
# ----------------------------------------------------------------------

def _relationships(snap: dict, sid: str, names: dict[str, str]) -> dict:
    rels = snap["relationships"]["relationships"]
    ents = {e["id"]: e for e in snap["relationships"]["entities"]}
    me = sid.upper()
    depends: list[dict] = []
    used: list[dict] = []
    own: list[dict] = []
    for r in rels:
        pe, ce = ents.get(r["fromEntityId"]), ents.get(r["toEntityId"])
        if not pe or not ce:
            continue
        pscreen, cscreen = pe.get("featureId"), ce.get("featureId")
        in_screens = me in {str(s).upper() for s in r.get("screens", [])}
        mine_parent = (pscreen or "").upper() == me
        mine_child = in_screens or (cscreen or "").upper() == me
        if not (mine_parent or mine_child):
            continue
        item = {
            "id": r["id"], "parentTable": pe["name"], "parentScreen": pscreen,
            "parentScreenName": names.get(pscreen or "", ""), "childTable": ce["name"], "childScreen": cscreen,
            "childScreenName": names.get(cscreen or "", ""), "status": r["status"], "source": r["source"],
            "confidence": r["confidence"], "columns": r.get("childColumns", []), "required": bool(r["required"]),
            "kind": r["kind"], "note": r.get("note", ""),
            "evidence": [_ref(e) for e in r.get("evidence", [])][:4],
        }
        # both ends belong to this screen: its own header / detail tables
        (own if (mine_parent and mine_child) else used if mine_parent else depends).append(item)
    order = lambda x: (x["status"] != "confirmed", -x["confidence"], x["parentTable"], x["childTable"])  # noqa: E731
    return {"dependsOn": sorted(depends, key=order)[:80], "usedBy": sorted(used, key=order)[:80],
            "ownTables": sorted(own, key=order)[:40]}


# ----------------------------------------------------------------------
# one screen
# ----------------------------------------------------------------------

async def get_screen_detail(screen_id: str, force: bool = False) -> dict | None:
    hit = await kc.lookup_screen(screen_id)
    if hit is None:
        return None
    sid = hit["screen_id"]
    cached = _screen_cache.get(sid.upper())
    if cached and not force and (time.time() - cached[0]) < _CACHE_SECONDS:
        return cached[1]

    snap = await kc.get_snapshot()
    cat_feature = next((f for f in snap["catalog"]["features"] if f["id"] == sid), {})

    feat_pts = await _read({"must": [
        {"key": "knowledge_type", "match": {"value": "UsageFeature"}},
        {"key": "screen_id", "match": {"value": sid}},
    ]}, _FEATURE_KEYS)
    fp = feat_pts[0] if feat_pts else {}
    aliases = _strs(fp.get("alias_screen_ids")) or _strs(cat_feature.get("aliasScreenIds"))
    ids = list(dict.fromkeys([sid, *aliases]))
    by_ids = {"key": "screen_id", "match": {"any": ids}}

    field_pts, other_pts = await asyncio.gather(
        _read({"must": [{"key": "knowledge_type", "match": {"value": "FieldKnowledge"}}, by_ids]}, _FIELD_KEYS),
        _read({"must": [by_ids], "must_not": [
            {"key": "knowledge_type", "match": {"any": ["FieldKnowledge", "UsageFeature"]}},
        ]}, _OTHER_KEYS),
    )

    # ---- fields ----
    try:
        kept = {f["name"] for f in kc.select_screen_fields(field_pts)["fields"]}
    except Exception:
        kept = set()
    fields = [_shape_field(p) for p in field_pts]
    for f in fields:
        f["inGenerator"] = f["name"] in kept
    fields.sort(key=lambda f: (f["order"] if f["order"] is not None else 10 ** 6, f["name"].lower()))
    tables = _tables(fields)
    main_table = next((t["table"] for t in tables if t["primaryKey"]), tables[0]["table"] if tables else "")

    # ---- evidence-derived endpoints and table access ----
    evidence = [{"source": _str(_d(e).get("source")), "detail": _str(_d(e).get("detail"))} for e in _l(fp.get("evidence"))]
    endpoints: dict[tuple[str, str], dict] = {}
    for f in fields:
        for e in f["backend"]["endpoints"]:
            if e["route"]:
                endpoints.setdefault((e["method"], e["route"]), e)
    table_access: list[dict] = []
    for e in evidence:
        m = _HTTP_RE.match(e["detail"])
        if m:
            endpoints.setdefault((m.group(1).upper(), m.group(2)),
                                 {"method": m.group(1).upper(), "route": m.group(2), "file": e["source"]})
        t = _TABLE_ACCESS_RE.match(e["detail"])
        if t:
            table_access.append({"table": t.group(1).upper(), "access": t.group(2).lower(), "source": e["source"]})
    endpoint_list = sorted(endpoints.values(), key=lambda e: (e["route"], e["method"]))

    # ---- the other knowledge types ----
    sections, faqs, workflows, notes = [], [], [], []
    business = how_to = marketing = None
    for p in other_pts:
        kt = _str(p.get("knowledge_type"))
        if kt == "SectionKnowledge":
            sections.append(_parse_section(p))
        elif kt == "FAQ":
            faqs.append(_parse_faq(p))
        elif kt == "Workflow":
            workflows.append(_text_block(p))
        elif kt == "BusinessValue" and business is None:
            business = _parse_business_value(p)
        elif kt == "HowTo" and how_to is None:
            how_to = _parse_how_to(p)
        elif kt == "MarketingCopy" and marketing is None:
            marketing = _text_block(p)
        else:
            notes.append({"type": kt, "title": _str(p.get("title")), "content": _str(p.get("content")),
                          "knowledgeId": _str(p.get("knowledge_id")), "screenId": _str(p.get("screen_id"))})
    faqs.sort(key=_faq_order)
    sections.sort(key=lambda s: (s["name"] != "main form", s["name"].lower()))

    # ---- relationships ----
    names = {f["id"]: f["name"] for f in snap["catalog"]["features"]}
    relationships = _relationships(snap, sid, names)

    hidden = sum(1 for f in fields if f["visible"] is False or f["system"])
    result = {
        "screen": {
            "screenId": sid,
            "screenName": _str(fp.get("screen_name")) or _str(cat_feature.get("screenName")) or hit.get("screen_name", ""),
            "feature": _str(fp.get("feature")),
            "product": _str(fp.get("product")),
            "module": _str(fp.get("module")) or hit.get("module", ""),
            "moduleName": _str(cat_feature.get("moduleName")),
            "functionality": _str(fp.get("functionality")),
            "capability": _str(fp.get("capability")),
            "capabilityBasis": _str(fp.get("capability_basis")),
            "capabilityNeedsReview": bool(fp.get("capability_needs_review")),
            "category": _str(fp.get("category")) or _str(cat_feature.get("category")),
            "readiness": _str(fp.get("readiness")) or _str(cat_feature.get("readiness")),
            "aliases": aliases,
            "migrationGaps": _int(fp.get("migration_gaps")) or 0,
            "found": bool(fp),
            "description": _str(cat_feature.get("description")),
            "aiSummary": _str(fp.get("ai_summary")),
            "content": _str(fp.get("content")),
            "sourceTypes": _strs(fp.get("source_types")),
            "publicationStatus": _str(fp.get("publication_status")),
            "knowledgeVersion": _str(fp.get("knowledge_version")),
            "generatedAt": _str(fp.get("generated_at")),
            "knowledgeReviewRequired": bool(fp.get("knowledge_review_required")),
            **_meta(fp),
        },
        "claims": {"verified": _strs(fp.get("verified_claims")), "review": _strs(fp.get("review_claims"))},
        "evidence": evidence,
        "generation": {
            "generatable": cat_feature.get("generatable") is not False,
            "estimatedRows": cat_feature.get("estimatedRows"),
            "basis": _str(cat_feature.get("estimatedRowsBasis")),
            "dependsOn": _strs(cat_feature.get("dependencies")),
        },
        "counts": {
            "fields": len(fields), "hiddenFields": hidden, "mandatoryFields": sum(1 for f in fields if f["mandatory"]["required"]),
            "tables": len(tables), "endpoints": len(endpoint_list), "sections": len(sections),
            "dependsOn": len(relationships["dependsOn"]), "usedBy": len(relationships["usedBy"]),
            "ownTables": len(relationships["ownTables"]), "faqs": len(faqs),
        },
        "sections": sections,
        "fields": fields,
        "tables": tables,
        "mainTable": main_table,
        "tableAccess": table_access,
        "endpoints": endpoint_list,
        "relationships": relationships,
        "businessValue": business,
        "howTo": how_to,
        "faqs": faqs,
        "marketing": marketing,
        "workflows": workflows,
        "notes": notes,
    }
    _screen_cache[sid.upper()] = (time.time(), result)
    return result


# ----------------------------------------------------------------------
# one module
# ----------------------------------------------------------------------

async def get_module_overview(module: str, force: bool = False) -> dict:
    code = (module or "").strip().lower()
    cached = _module_cache.get(code)
    if cached and not force and (time.time() - cached[0]) < _CACHE_SECONDS:
        return cached[1]

    by_module = {"key": "module", "match": {"value": code}}
    mod_pts, brochure_pts, cap_pts, other_pts = await asyncio.gather(
        _read({"must": [{"key": "knowledge_type", "match": {"value": "UsageModule"}}, by_module]}, _MODULE_KEYS),
        _read({"must": [{"key": "knowledge_type", "match": {"value": "ModuleBrochure"}}, by_module]}, _OTHER_KEYS + ["source_types", "generated_at", "knowledge_version"]),
        _read({"must": [{"key": "knowledge_type", "match": {"value": "UsageCapability"}}, by_module]}, _CAP_KEYS),
        _read({"must": [
            {"key": "knowledge_type", "match": {"any": ["Process", "BusinessRule", "Configuration", "Document", "BusinessSummary"]}},
            by_module,
            {"key": "screen_id", "match": {"value": ""}},
        ]}, _OTHER_KEYS),
    )

    mp = mod_pts[0] if mod_pts else {}
    overview = {
        "title": _str(mp.get("title")), "content": _str(mp.get("content")),
        "functionality": _str(mp.get("functionality")),
        "statistics": {k: v for k, v in _d(mp.get("statistics")).items() if _num(v) is not None},
        "generatedAt": _str(mp.get("generated_at")), **_meta(mp),
    } if mp else None

    brochure = None
    brochure_text = ""
    if brochure_pts:
        bp = brochure_pts[0]
        brochure_text = _str(bp.get("content"))
        head, parts = _marked(brochure_text, ["Capabilities:", "Ideal for:", "Key facts:", "Possible industries (recommendation):"])
        ideal = [x.strip().rstrip(".") for x in parts.get("Ideal for:", "").split(",") if x.strip()]
        brochure = {
            "intro": re.sub(r"^.*?module brochure\.\s*", "", head, flags=re.I).strip(),
            "idealFor": ideal, "keyFacts": _bullets(parts.get("Key facts:", "")),
            "industries": _industries(parts.get("Possible industries (recommendation):", "")),
            "content": brochure_text, "sourceTypes": _strs(bp.get("source_types")),
            "generatedAt": _str(bp.get("generated_at")), "knowledgeVersion": _str(bp.get("knowledge_version")),
            **_meta(bp),
        }

    capabilities = []
    for c in cap_pts:
        name = _str(c.get("capability"))
        desc = ""
        if name and brochure_text:
            m = re.search(re.escape(name) + r":\s*(.*?)\s*\(features:", brochure_text, re.S)
            if m:
                desc = m.group(1).strip()
        capabilities.append({
            "name": name, "description": desc, "summary": _str(c.get("content")),
            "features": _strs(c.get("features")), "readyFeatures": _int(c.get("ready_features")) or 0,
            "basis": _str(c.get("capability_basis")), "needsReview": bool(c.get("capability_needs_review")),
        })
    capabilities.sort(key=lambda c: (-len(c["features"]), c["name"].lower()))

    notes = [{"type": _str(p.get("knowledge_type")), "title": _str(p.get("title")), "content": _str(p.get("content")),
              "knowledgeId": _str(p.get("knowledge_id"))} for p in other_pts]

    result = {"module": code, "overview": overview, "brochure": brochure, "capabilities": capabilities, "notes": notes}
    _module_cache[code] = (time.time(), result)
    return result