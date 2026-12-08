"""Data features of a screen: the ways its demo data can vary.

A "feature" here is one combination or case the generated data of a screen can show (every option of a dropdown, names in
several languages, a three-level hierarchy, paid / partly paid / overdue, a date in the past and one in the future, ...).

Where it comes from:
  1. RULES (always, free, instant): worked out from what PIE holds for the screen, via service/kms_screen_detail.py
     (field types, real dropdown options, lookups and foreign keys, mandatory and conditional rules, validations, sections,
     child tables, calculations). Nothing is invented: options are the real ones.
  2. AI (only when asked, then remembered): Agents/feature_discovery_agent.py adds the cases PIE cannot tell, for screens
     where PIE is thin. Stored in the table ddpa_screen_features so it is not paid for twice.

The Volume step (Stage 2) and the Generator read these features to decide what the generated rows must cover.
"""
import logging
import re
import time
from datetime import datetime
from typing import Any

from Agents import feature_discovery_agent
from service import kms_screen_detail, option_plan
from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------------------------------------------------
# kinds
# ---------------------------------------------------------------------------------------------------------------------

KIND_LABELS = {
    "dropdown_options": "Dropdown options",
    "option_combination": "Option combinations",
    "status_lifecycle": "Status / lifecycle",
    "currency_variants": "Currencies",
    "language_variants": "Languages",
    "geography_variants": "Geography",
    "name_styles": "Name styles",
    "regional_formats": "Regional formats",
    "date_range": "Dates",
    "numeric_range": "Numbers and amounts",
    "flag_toggle": "Yes / no flags",
    "parent_link": "Links to other screens",
    "hierarchy_levels": "Hierarchy levels",
    "child_rows": "Child rows",
    "optional_section": "Optional sections",
    "completeness": "Completeness",
    "conditional_rule": "Conditional rules",
    "calculated_field": "Calculated fields",
    "validation_boundary": "Validation boundaries",
    "text_length": "Text lengths",
    "volume_pattern": "Volume",
    "scenario": "Business scenarios",
}
_KIND_ORDER = list(KIND_LABELS)
MAX_PER_KIND = 14

_TABLE_READY = False


def _s(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "x"


def _feat(kind: str, title: str, description: str, *, key: str = "", fields: list[str] | None = None,
          options: list[str] | None = None, options_total: int | None = None, variants: list[str] | None = None,
          combinations: int | None = None, examples: list[str] | None = None, rules: list[str] | None = None,
          note: str = "") -> dict:
    return {
        "id": f"{kind}:{_slug(key or title)}",
        "kind": kind,
        "title": title,
        "description": description,
        "fields": fields or [],
        "options": options or [],
        "optionsTotal": options_total if options_total is not None else len(options or []),
        "variants": variants or [],
        "combinations": combinations,
        "examples": examples or [],
        "rules": rules or [],
        "note": note,
        "source": "pie",
    }


# ---------------------------------------------------------------------------------------------------------------------
# reading a PIE field
# ---------------------------------------------------------------------------------------------------------------------

_RE_CURRENCY = re.compile(r"currenc", re.I)
_RE_LANGUAGE = re.compile(r"language|locale|\blang\b", re.I)
_RE_GEO = re.compile(r"country|state|province|city|district|region|taluk|pin ?code|zip|postal|address|location|area", re.I)
_RE_PERSON = re.compile(
    r"(first|last|middle|full|father|mother|spouse|guardian|nominee|contact|employee|candidate|applicant|patient|"
    r"student|customer|vendor|supplier|member|holder)[\s_]*name|salutation|\bsurname\b", re.I)
_RE_FORMAT = re.compile(
    r"\bgst|\bpan\b|aadhaar|aadhar|\bvat\b|\btin\b|\bifsc|swift|iban|\bssn\b|phone|mobile|telephone|e-?mail|passport|"
    r"licen[cs]e|bank account|account (no|number)|pin ?code|zip|postal", re.I)
_RE_STATUS = re.compile(r"status|\bstage\b|\bphase\b|\bstate\b$", re.I)
_RE_PERCENT = re.compile(r"percent|%|\bpct\b", re.I)
_RE_AMOUNT = re.compile(r"amount|amt|price|cost|rate|salary|total|balance|value|fee|tax|discount|qty|quantity|limit", re.I)
_RE_PARENT = re.compile(r"\bparent\b|reports?[\s_]*to|under\b", re.I)
_PAIR_WORDS = [("from", "to"), ("start", "end"), ("begin", "end"), ("effective", "expiry"), ("valid from", "valid to"),
               ("opening", "closing")]


def _text(f: dict) -> str:
    return f"{f.get('name', '')} {f.get('label', '')}".lower()


def _types(f: dict) -> str:
    t = f.get("type") or {}
    db = f.get("database") or {}
    return " ".join(_s(x) for x in (t.get("form"), t.get("ui"), t.get("backend"), t.get("database"), db.get("dataType"))).lower()


def _is_bool(f: dict) -> bool:
    return bool(re.search(r"bool|\bbit\b|checkbox|switch|toggle", _types(f)))


def _is_date(f: dict) -> bool:
    return bool(re.search(r"date|time", _types(f))) or bool(re.search(r"\bdate\b|\bdob\b", _text(f)))


def _is_number(f: dict) -> bool:
    if _is_bool(f) or _is_date(f):
        return False
    return bool(re.search(r"\bint|decimal|numeric|float|double|money|number|percent", _types(f))) or bool(_RE_AMOUNT.search(_text(f)) and not re.search(r"char|text|string", _types(f)))


def _is_text(f: dict) -> bool:
    return bool(re.search(r"char|text|string", _types(f))) and not _is_number(f)


def _label(f: dict) -> str:
    return _s(f.get("label")) or _s(f.get("name"))


def _options(f: dict) -> tuple[list[str], int]:
    opts = [o for o in (f.get("allowedValues") or []) if _s(o)]
    total = int(f.get("allowedValuesTotal") or len(opts))
    return opts, total


def _usable(f: dict) -> bool:
    return not f.get("system") and f.get("visible") is not False and bool(_s(f.get("name")))


# ---------------------------------------------------------------------------------------------------------------------
# the rules
# ---------------------------------------------------------------------------------------------------------------------

def build_rule_features(detail: dict) -> list[dict]:
    fields = [f for f in detail.get("fields") or [] if _usable(f)]
    main_table = _s(detail.get("mainTable")).upper()
    out: list[dict] = []

    # ---- dropdowns ---------------------------------------------------------------------------------------------
    large = option_plan.large_list_size()
    crossable: list[tuple[dict, int]] = []
    for f in fields:
        opts, total = _options(f)
        if total < 2:
            continue
        label, name, text = _label(f), f["name"], _text(f)
        shown = f"{label} ({total} options)"
        if _RE_CURRENCY.search(text):
            out.append(_feat("currency_variants", f"{label}: every currency", "The screen offers a fixed list of currencies. The data uses every one of them, and each row's amounts are sized for its own currency.",
                             key=name, fields=[name], options=opts, options_total=total,
                             variants=["every listed currency appears at least once", "amounts scaled to the row's currency", "base currency and foreign currencies side by side"]))
        elif _RE_LANGUAGE.search(text):
            out.append(_feat("language_variants", f"{label}: every language", "The screen offers a fixed list of languages. Each one appears, with text that matches it.",
                             key=name, fields=[name], options=opts, options_total=total,
                             variants=["every listed language appears at least once", "text fields written in the row's language"]))
        elif _RE_STATUS.search(text):
            out.append(_feat("status_lifecycle", f"{label}: every state", "Each state of the lifecycle is shown, so the demo can walk through the whole life of a record.",
                             key=name, fields=[name], options=opts, options_total=total,
                             variants=["every state appears at least once", "early, middle and final states", "closed or inactive records next to active ones"]))
        else:
            kind = "dropdown_options"
            note = "" if total <= large else f"A long list ({total}): it is not crossed with other dropdowns, but spread across the rows."
            out.append(_feat(kind, shown, "Every option of this dropdown is used, so the screen shows each case it allows.",
                             key=name, fields=[name], options=opts, options_total=total,
                             variants=["every option appears at least once", "options spread evenly, not clustered"], note=note))
        if total <= large:
            crossable.append((f, total))

    if len(crossable) >= 2:
        product = 1
        for _, n in crossable:
            product = min(product * n, 10 ** 9)
        limit = option_plan.max_combination_rows()
        counts = sorted((n for _, n in crossable), reverse=True)
        if product <= limit:
            note = f"Every full combination is {product} rows. All of them are used unless combinations are impossible in the real business."
        else:
            note = f"Every full combination is {product} rows, more than the {limit} safety limit, so every PAIR of options is covered (at least {counts[0] * counts[1]} rows)."
        out.append(_feat(
            "option_combination", f"Combinations of {len(crossable)} dropdowns",
            "The dropdowns of this screen are combined, so the demo shows every case that can really exist.",
            key="cross", fields=[f["name"] for f, _ in crossable], combinations=product,
            variants=[f"{_label(f)}: {n} options" for f, n in crossable], note=note))

    # ---- flags ---------------------------------------------------------------------------------------------------
    flags = [f for f in fields if _is_bool(f) and _options(f)[1] < 2]
    if flags:
        out.append(_feat("flag_toggle", f"Yes / no flags ({len(flags)})", "Each flag is on for some rows and off for others, including both together.",
                         key="flags", fields=[f["name"] for f in flags], combinations=min(2 ** len(flags), 10 ** 9),
                         variants=[_label(f) for f in flags][:12] + ["all on", "all off", "mixed"]))

    # ---- dates ---------------------------------------------------------------------------------------------------
    dates = [f for f in fields if _is_date(f) and _options(f)[1] < 2]
    used: set[str] = set()
    for a, b in _PAIR_WORDS:
        starts = [f for f in dates if a in _text(f) and f["name"] not in used]
        ends = [f for f in dates if re.search(rf"\b{b}\b", _text(f)) and f["name"] not in used]
        if starts and ends:
            s_f, e_f = starts[0], ends[0]
            used.update({s_f["name"], e_f["name"]})
            out.append(_feat("date_range", f"Period: {_label(s_f)} to {_label(e_f)}", "The two dates form a period. The data shows periods in every position relative to today and never ends before it starts.",
                             key=f"{s_f['name']}-{e_f['name']}", fields=[s_f["name"], e_f["name"]],
                             variants=["already finished", "running now", "starts in the future", "open-ended (no end date), if the field is optional", "one-day period", "multi-year period", "crossing a financial year end"]))
    rest = [f for f in dates if f["name"] not in used]
    if rest:
        out.append(_feat("date_range", f"Dates ({len(rest)} field{'s' if len(rest) != 1 else ''})", "Dates are spread over the past, today and the future, including calendar edges.",
                         key="dates", fields=[f["name"] for f in rest],
                         variants=["past (last 2 years)", "this month", "future", "month end / month start", "financial year start and end", "leap day", "weekend and public holiday"]))

    # ---- numbers ---------------------------------------------------------------------------------------------
    numbers = [
        f for f in fields
        if _is_number(f) and _options(f)[1] < 2 and not (f.get("database") or {}).get("primaryKey")
        and not (f.get("database") or {}).get("foreignKey") and not (f.get("database") or {}).get("lookupDisplay")
    ]
    for f in numbers[:MAX_PER_KIND]:
        pct = bool(_RE_PERCENT.search(_text(f)))
        rules = [v["rule"] for v in (f.get("validations") or []) if v.get("rule")][:4]
        variants = (["0%", "small percentage", "typical percentage", "100%", "fractional (12.5)"] if pct
                    else ["zero or minimum allowed", "small", "typical", "large", "round figures and odd figures", "with decimals where the type allows"])
        out.append(_feat("numeric_range", f"{_label(f)}: range of values", "The values cover the whole useful range, not only typical ones.",
                         key=f["name"], fields=[f["name"]], variants=variants, rules=rules))

    # ---- names and formats ---------------------------------------------------------------------------------------
    people = [f for f in fields if _RE_PERSON.search(_text(f)) and _options(f)[1] < 2]
    if people:
        out.append(_feat("name_styles", f"Person names ({', '.join(_label(f) for f in people[:4])})", "Names come in the styles of the profile's languages and regions, so the demo looks local.",
                         key="names", fields=[f["name"] for f in people],
                         variants=["Indian regional names (Tamil, Hindi, Telugu, Malayalam, Kannada, Bengali)", "English names", "Arabic names", "East Asian names", "European names with accents",
                                   "with initials and honorifics", "long and short names", "same family name across rows"]))
    fmts = [f for f in fields if _RE_FORMAT.search(_text(f)) and _options(f)[1] < 2]
    for f in fmts[:MAX_PER_KIND]:
        out.append(_feat("regional_formats", f"{_label(f)}: regional format", "The value follows the real format of the profile's country, and other countries' formats where the screen allows them.",
                         key=f["name"], fields=[f["name"]], variants=["valid format for the profile's country", "format of another country", "with and without separators, as the field allows"]))
    geos = [f for f in fields if _RE_GEO.search(_text(f)) and _options(f)[1] < 2 and not (f.get("database") or {}).get("foreignKey")]
    if geos:
        out.append(_feat("geography_variants", f"Places ({', '.join(_label(f) for f in geos[:4])})", "Places are real and consistent: a city belongs to its state, a state to its country, and the postal code fits the city.",
                         key="geo", fields=[f["name"] for f in geos],
                         variants=["several cities of the profile's region", "metro and small town", "other countries where the screen allows it", "matching postal / zip codes"]))

    # ---- links ---------------------------------------------------------------------------------------------------
    for f in fields:
        db = f.get("database") or {}
        fk = db.get("foreignKey") or db.get("lookupDisplay") or {}
        table = _s(fk.get("table"))
        if not table:
            continue
        if table.upper() == main_table or _RE_PARENT.search(_text(f)):
            out.append(_feat("hierarchy_levels", f"{_label(f)}: hierarchy", "Records point at another record of the same screen, so the data forms a tree.",
                             key=f["name"], fields=[f["name"]],
                             variants=["top level (no parent)", "second level", "third level or deeper", "several children under one parent", "a parent with no children"]))
        else:
            out.append(_feat("parent_link", f"{_label(f)}: linked to {table}", f"The value must be a record that exists on the {table} screen, so both screens agree.",
                             key=f["name"], fields=[f["name"]],
                             variants=["every parent record is used at least once", "one parent used by many rows", "a parent that is not used", "same parent value as on the other screens"],
                             note="Parents are generated first, or reused from the stored data."))
    for f in fields:
        child = _s((f.get("database") or {}).get("childTable"))
        if child:
            out.append(_feat("child_rows", f"Child rows in {child}", "The record owns rows in a child table, so the demo shows records with different numbers of them.",
                             key=child, fields=[f["name"]], variants=["no child rows", "one child row", "a few child rows", "many child rows"]))

    # ---- completeness, sections --------------------------------------------------------------------------------
    optional = [f for f in fields if not (f.get("mandatory") or {}).get("required")]
    if optional and any((f.get("mandatory") or {}).get("required") for f in fields):
        out.append(_feat("completeness", "Complete and minimal records", "Some rows fill every field, others only the mandatory ones, as real users do.",
                         key="completeness", fields=[f["name"] for f in optional][:60],
                         variants=["only mandatory fields filled", "everything filled", "a realistic mix", "optional fields that go together filled together"],
                         note=f"{len(optional)} optional and {len(fields) - len(optional)} mandatory fields."))
    for sec in detail.get("sections") or []:
        mandatory = sec.get("mandatory") or []
        name = _s(sec.get("name"))
        if name and name != "main form" and not mandatory and len(sec.get("fields") or []) >= 2:
            out.append(_feat("optional_section", f"Section “{name}”: filled and empty", "The whole section is optional: some rows use it, some leave it blank.",
                             key=name, fields=[], variants=["section filled", "section left empty", "section partly filled"],
                             note=f"{len(sec.get('fields') or [])} fields."))

    # ---- rules ---------------------------------------------------------------------------------------------------
    cond_count = 0
    for f in fields:
        cond = (f.get("mandatory") or {}).get("conditional")
        deps = [d for d in (f.get("dependencies") or []) if d.get("detail") or d.get("fields")]
        if (cond or deps) and cond_count < MAX_PER_KIND:
            cond_count += 1
            rule_text = [_s(cond)] if cond else []
            rule_text += [_s(d.get("detail")) or ("depends on " + ", ".join(d.get("fields") or [])) for d in deps][:3]
            out.append(_feat("conditional_rule", f"{_label(f)}: depends on other fields", "The field is required or allowed only in some situations. The data shows the situation where it applies and where it does not.",
                             key=f["name"], fields=[f["name"], *[x for d in deps for x in (d.get("fields") or [])]][:6],
                             variants=["condition met: field filled", "condition not met: field empty"], rules=[r for r in rule_text if r]))
    for f in [x for x in fields if _s(x.get("calculation"))][:MAX_PER_KIND]:
        out.append(_feat("calculated_field", f"{_label(f)}: calculated", "The value is calculated from other fields, so the data keeps the calculation correct on every row.",
                         key=f["name"], fields=[f["name"]], rules=[_s(f["calculation"])[:300]], variants=["value follows the calculation exactly"]))
    vcount = 0
    for f in fields:
        rules = [v["rule"] for v in (f.get("validations") or []) if v.get("rule")]
        if rules and vcount < MAX_PER_KIND and not (f.get("mandatory") or {}).get("conditional"):
            vcount += 1
            out.append(_feat("validation_boundary", f"{_label(f)}: validation limits", "The field has validation rules. Rows sit inside them, including right at the edges.",
                             key=f["name"], fields=[f["name"]], rules=rules[:4], variants=["well inside the limits", "exactly at a limit", "typical value"]))

    texts = [f for f in fields if _is_text(f) and _options(f)[1] < 2 and ((f.get("maxLength") or {}).get("form") or (f.get("maxLength") or {}).get("database"))]
    if texts:
        out.append(_feat("text_length", f"Text lengths ({len(texts)} text fields)", "Text fields have a size limit. Values are short, typical and close to the limit, and never longer than it.",
                         key="text", fields=[f["name"] for f in texts][:60],
                         variants=["short", "typical", "close to the field's limit", "never over the limit"],
                         note="Limits: " + ", ".join(f"{_label(f)} {((f.get('maxLength') or {}).get('form') or (f.get('maxLength') or {}).get('database'))}" for f in texts[:8])))

    # ---- volume --------------------------------------------------------------------------------------------------
    gen = detail.get("generation") or {}
    if gen.get("generatable") is not False:
        est = gen.get("estimatedRows")
        out.append(_feat("volume_pattern", "Volume of data", "How many rows are typical for this screen in a real customer.",
                         key="volume", combinations=est if isinstance(est, int) else None,
                         variants=["small demo set", "typical customer", "large set for lists, paging and search"],
                         note=_s(gen.get("basis")) or (f"Typical size: about {est} rows." if est else "")))

    # ---- order and cap -------------------------------------------------------------------------------------------
    out.sort(key=lambda x: _KIND_ORDER.index(x["kind"]) if x["kind"] in _KIND_ORDER else 99)
    return out


# ---------------------------------------------------------------------------------------------------------------------
# AI part: stored so it is not paid for twice
# ---------------------------------------------------------------------------------------------------------------------

async def _ensure_table() -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ddpa_screen_features (
                screen_id   TEXT PRIMARY KEY,
                ai_features JSONB NOT NULL DEFAULT '[]'::jsonb,
                model       TEXT,
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    _TABLE_READY = True


async def _load_ai(screen_id: str) -> tuple[list[dict], str | None]:
    try:
        await _ensure_table()
        async with get_pool().acquire() as conn:
            row = await conn.fetchrow("SELECT ai_features, updated_at FROM ddpa_screen_features WHERE screen_id = $1", screen_id.upper())
    except Exception:  # noqa: BLE001
        logger.exception("screen_features: could not read the stored AI features of %s", screen_id)
        return [], None
    if not row:
        return [], None
    feats = row["ai_features"] if isinstance(row["ai_features"], list) else []
    at: datetime | None = row["updated_at"]
    return [x for x in feats if isinstance(x, dict)], at.isoformat() if at else None


async def _save_ai(screen_id: str, feats: list[dict]) -> str | None:
    try:
        await _ensure_table()
        from Agents.llm import get_model
        async with get_pool().acquire() as conn:
            at = await conn.fetchval(
                """
                INSERT INTO ddpa_screen_features (screen_id, ai_features, model, updated_at)
                VALUES ($1, $2::jsonb, $3, NOW())
                ON CONFLICT (screen_id) DO UPDATE SET ai_features = EXCLUDED.ai_features, model = EXCLUDED.model, updated_at = NOW()
                RETURNING updated_at
                """,
                screen_id.upper(), feats, get_model(),
            )
        return at.isoformat() if at else None
    except Exception:  # noqa: BLE001
        logger.exception("screen_features: could not store the AI features of %s", screen_id)
        return None


def _ai_item(raw: dict, idx: int) -> dict:
    title = _s(raw.get("title"))
    return {
        "id": f"ai:{_slug(title)}:{idx}",
        "kind": raw.get("kind") or "scenario",
        "title": title,
        "description": _s(raw.get("description")),
        "fields": raw.get("fields") or [],
        "options": [],
        "optionsTotal": 0,
        "variants": raw.get("variants") or [],
        "combinations": None,
        "examples": raw.get("examples") or [],
        "rules": [],
        "note": "",
        "source": "ai",
    }


# ---------------------------------------------------------------------------------------------------------------------
# public
# ---------------------------------------------------------------------------------------------------------------------

async def get_screen_features(screen_id: str, force: bool = False, ai: bool = False) -> dict | None:
    """None when the screen is not in KMS. `force` re-reads PIE; `ai` asks the model for more features and keeps them."""
    detail = await kms_screen_detail.get_screen_detail(screen_id, force=force)
    if detail is None:
        return None
    sid = detail["screen"]["screenId"]
    rule_feats = build_rule_features(detail)

    ai_feats, ai_at = await _load_ai(sid)
    ai_error: str | None = None
    if ai:
        fresh, ai_error = await feature_discovery_agent.discover_features(detail, [f["title"] for f in rule_feats])
        if fresh is not None:
            saved_at = await _save_ai(sid, fresh)
            ai_feats, ai_at = fresh, saved_at or datetime.utcnow().isoformat()

    items = [*rule_feats, *[_ai_item(x, i) for i, x in enumerate(ai_feats)]]
    by_kind: dict[str, int] = {}
    for it in items:
        by_kind[it["kind"]] = by_kind.get(it["kind"], 0) + 1
    combos = next((it["combinations"] for it in items if it["kind"] == "option_combination"), None)
    scr = detail["screen"]
    return {
        "screenId": sid,
        "screenName": scr.get("screenName") or sid,
        "module": scr.get("module"),
        "moduleName": scr.get("moduleName"),
        "category": scr.get("category"),
        "generatable": (detail.get("generation") or {}).get("generatable") is not False,
        "readAt": int(time.time()),
        "features": items,
        "kindLabels": KIND_LABELS,
        "summary": {
            "total": len(items),
            "fromPie": len(rule_feats),
            "fromAi": len(ai_feats),
            "byKind": by_kind,
            "dropdownCombinations": combos,
            "fieldsRead": len(detail.get("fields") or []),
        },
        "ai": {"updatedAt": ai_at, "error": ai_error, "ran": ai},
    }