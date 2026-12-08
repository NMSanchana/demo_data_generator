import difflib
import logging
import re
from datetime import datetime

logger = logging.getLogger(__name__)

MAX_AGENT_ROWS = 40
SAMPLE_ROWS = 10

_TRUE = {"true", "1", "yes", "y", "t", "active", "enabled"}
_FALSE = {"false", "0", "no", "n", "f", "inactive", "disabled"}
_NUMBER = re.compile(r"^[+-]?\d+(\.\d+)?$")
_CODE_LIKE_TOKENS = {"phone", "mobile", "tel", "fax", "zip", "pin", "postal", "code", "no", "number", "id"}
_DATE_FORMATS = (
    "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S",
    "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y", "%Y/%m/%d", "%d-%b-%Y", "%d %b %Y", "%d %B %Y",
    "%b %d, %Y", "%B %d, %Y", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M", "%Y%m%d",
)


def norm(value) -> str:
    return str(value).strip().casefold()


def blank(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def field_name(field: dict) -> str:
    return str(field.get("field_name") or field.get("name") or "")


def name_tokens(name: str) -> set[str]:
    return {t.lower() for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)}


def type_kind(field: dict) -> str | None:
    toks = set(re.findall(r"[a-z]+", str(field.get("data_type") or "").lower()))
    if toks & {"bit", "bool", "boolean", "checkbox"}:
        return "bool"
    if toks & {"int", "integer", "bigint", "smallint", "tinyint"}:
        return "int"
    if toks & {"decimal", "numeric", "number", "float", "double", "money", "real", "currency", "percent"}:
        return "decimal"
    if toks & {"date", "datetime", "timestamp"}:
        return "date"
    return None


def max_length(field: dict) -> int | None:
    ml = field.get("max_length")
    if isinstance(ml, bool) or not isinstance(ml, int) or ml <= 0:
        return None
    return ml


def option_maps(field: dict) -> tuple[dict[str, str], dict[str, str]]:
    labels: dict[str, str] = {}
    codes: dict[str, str] = {}
    for o in field.get("options") or []:
        if isinstance(o, dict):
            label, value = o.get("label"), o.get("value")
            if label is not None and str(label).strip():
                labels[norm(label)] = str(label)
            if value is not None and str(value).strip():
                codes[norm(value)] = str(label if label is not None else value)
        elif o is not None and str(o).strip():
            labels[norm(o)] = str(o)
    if not labels:
        for a in field.get("allowed_values") or []:
            if a is not None and str(a).strip():
                labels[norm(a)] = str(a)
    return labels, codes


def parse_date(text: str) -> datetime | None:
    t = text.strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(t, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return None


def clean_number(text: str) -> str | None:
    t = re.sub(r"[,\s]", "", text)
    t = re.sub(r"^[^\d+\-.]+|[^\d.]+$", "", t)
    return t if _NUMBER.match(t) else None


def cut(value, limit: int) -> str:
    return str(value).strip()[:limit].rstrip()


def variant(value, limit: int | None, taken: set[str]) -> str | None:
    base = str(value).strip()
    if not base:
        return None
    sep = " " if " " in base else "-"
    for n in range(2, 500):
        suffix = f"{sep}{n}"
        head = base
        if limit and len(base) + len(suffix) > limit:
            head = base[: max(1, limit - len(suffix))]
        cand = f"{head}{suffix}"
        if limit and len(cand) > limit:
            cand = str(n)[-limit:]
        if norm(cand) not in taken and norm(cand) != norm(base):
            return cand
    return None


def identifier_fields(fields: list[dict]) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    for f in fields:
        name = field_name(f)
        if not name or f.get("fk_table"):
            continue
        if f.get("kind") == "identifier" or f.get("unique"):
            out.append((name, True))
        elif f.get("kind") == "name" and not f.get("fk_table"):
            out.append((name, False))
    return out


def issue(field: str | None, severity: str, code: str, message: str, suggestion=None, source: str = "rules") -> dict:
    return {"field": field, "severity": severity, "code": code, "message": message, "suggestion": suggestion, "source": source}


def cell_issues(field: dict, value) -> list[dict]:
    name = field_name(field)
    label = str(field.get("label") or name)
    out: list[dict] = []
    if blank(value):
        if field.get("required"):
            out.append(issue(name, "error", "required", f"{label} is required."))
        return out

    text = str(value).strip()
    labels, codes = option_maps(field)
    if labels:
        key = norm(text)
        if key in labels:
            return out
        if key in codes:
            out.append(issue(name, "warning", "option_code", f"'{text}' is the code of an option; the row should show its label '{codes[key]}'.", codes[key]))
            return out
        parts = [p for p in (x.strip() for x in text.split(",")) if p]
        if len(parts) > 1 and all(norm(p) in labels for p in parts):
            return out
        close = difflib.get_close_matches(key, list(labels), n=1, cutoff=0.6)
        shown = ", ".join(list(labels.values())[:8]) + (" ..." if len(labels) > 8 else "")
        out.append(issue(name, "error", "not_in_options", f"'{text}' is not one of the allowed options of {label}: {shown}.", labels[close[0]] if close else None))
        return out

    limit = max_length(field)
    if limit and len(text) > limit:
        out.append(issue(name, "error", "too_long", f"{label} is {len(text)} characters; at most {limit} are allowed.", cut(text, limit)))

    kind = type_kind(field)
    soft = bool(name_tokens(name) & _CODE_LIKE_TOKENS)
    if kind in ("int", "decimal"):
        if isinstance(value, bool):
            out.append(issue(name, "error", "not_number", f"{label} must be a number."))
        elif isinstance(value, (int, float)):
            if kind == "int" and isinstance(value, float) and not value.is_integer():
                out.append(issue(name, "error", "not_whole", f"{label} must be a whole number.", str(round(value))))
        else:
            cleaned = clean_number(text)
            sev = "warning" if soft else "error"
            if cleaned is None:
                out.append(issue(name, sev, "not_number", f"'{text}' is not a number, but {label} is a number field."))
            elif kind == "int" and "." in cleaned:
                whole = cleaned.split(".")[0]
                if set(cleaned.split(".")[1]) == {"0"}:
                    out.append(issue(name, "warning", "format", f"{label} should be written as a whole number.", whole))
                else:
                    out.append(issue(name, sev, "not_whole", f"{label} must be a whole number.", str(round(float(cleaned)))))
            elif cleaned != text:
                out.append(issue(name, "warning", "format", f"{label} should contain only the number.", cleaned))
    elif kind == "bool":
        if isinstance(value, bool):
            pass
        elif isinstance(value, (int, float)) and value in (0, 1):
            pass
        elif norm(text) not in _TRUE | _FALSE:
            out.append(issue(name, "error", "not_boolean", f"'{text}' is not a yes/no value for {label}."))
    elif kind == "date":
        if parse_date(text) is None:
            out.append(issue(name, "error", "not_date", f"'{text}' is not a valid date for {label}."))
    return out


def check_rows(
    fields: list[dict],
    rows: list[dict],
    parent_pools: dict[str, dict[str, str]] | None = None,
    pushed_keys: dict[str, set[str]] | None = None,
) -> list[list[dict]]:
    parent_pools = parent_pools or {}
    pushed_keys = pushed_keys or {}
    by_name = {field_name(f): f for f in fields if field_name(f)}
    results: list[list[dict]] = [[] for _ in rows]

    for i, r in enumerate(rows):
        data = r.get("data") or {}
        for name, f in by_name.items():
            results[i].extend(cell_issues(f, data.get(name)))
            pool = parent_pools.get(name)
            value = data.get(name)
            if pool and not blank(value) and norm(value) not in pool:
                close = difflib.get_close_matches(norm(value), list(pool), n=1, cutoff=0.6)
                results[i].append(issue(
                    name, "error", "parent_missing",
                    f"'{str(value).strip()}' is not a value of the parent screen this field points at.",
                    pool[close[0]] if close else None,
                ))

    for name, strict in identifier_fields(fields):
        f = by_name.get(name, {})
        limit = max_length(f)
        taken = {norm(r.get("data", {}).get(name)) for r in rows if not blank((r.get("data") or {}).get(name))}
        first: dict[str, int] = {}
        for i, r in enumerate(rows):
            v = (r.get("data") or {}).get(name)
            if blank(v):
                continue
            k = norm(v)
            if k in first:
                new = variant(v, limit, taken)
                if new:
                    taken.add(norm(new))
                results[i].append(issue(
                    name, "error" if strict else "warning", "duplicate",
                    f"'{str(v).strip()}' is already used by row {first[k] + 1}; {name} must be different on every row.", new,
                ))
            else:
                first[k] = i
        used = pushed_keys.get(name) or set()
        if used:
            for i, r in enumerate(rows):
                if not r.get("edited") or r.get("pushed"):
                    continue
                v = (r.get("data") or {}).get(name)
                if blank(v) or norm(v) not in used:
                    continue
                new = variant(v, limit, taken | used)
                if new:
                    taken.add(norm(new))
                results[i].append(issue(
                    name, "error", "already_in_apm",
                    f"'{str(v).strip()}' was already saved in APM for this screen, so pushing it would be rejected.", new,
                ))
    return results


def status_of(issues: list[dict]) -> str:
    if any(x["severity"] == "error" for x in issues):
        return "block"
    if issues:
        return "warn"
    return "ok"


async def load_fields(screen_id: str | None, fields: list[dict]) -> list[dict]:
    needs = not fields or any(("data_type" not in f and "options" not in f and "max_length" not in f) for f in fields)
    if not needs or not screen_id:
        return fields
    try:
        from service import kms_catalog
        from tools.schema_parser import classify_fields
        info = await kms_catalog.get_screen_fields(screen_id)
        loaded = classify_fields(info.get("fields") or [])
    except Exception:
        logger.exception("row_verifier: could not read the field rules of %s", screen_id)
        return fields
    if not fields:
        return loaded
    known = {field_name(f): f for f in loaded}
    merged = []
    for f in fields:
        extra = known.get(field_name(f), {})
        merged.append({**{k: v for k, v in extra.items() if k not in ("selector", "source_tag")}, **f})
    return merged


async def load_parent_pools(profile_id: str | None, screen_id: str | None, fields: list[dict]) -> dict[str, dict[str, str]]:
    if not profile_id:
        return {}
    try:
        from service import relationship_planner, run_store
        owners = await relationship_planner.table_owners()
        own = str(screen_id or "").strip().upper()
        wanted: dict[str, tuple[str, str]] = {}
        for f in fields:
            table = str(f.get("fk_table") or "").upper()
            if not table:
                continue
            owner = owners.get(table)
            if owner and owner != own:
                wanted[field_name(f)] = (owner, str(f.get("fk_column") or ""))
        if not wanted:
            return {}
        stored = await run_store.stored_screen_data(profile_id, [o for o, _ in wanted.values()], max_rows=5000)
        pools: dict[str, dict[str, str]] = {}
        for name, (owner, column) in wanted.items():
            src = stored.get(owner)
            if not src:
                continue
            via = relationship_planner._pick_parent_field(src.get("fields") or [], column)
            if not via:
                continue
            pool = {norm(r.get(via)): str(r.get(via)) for r in src.get("rows") or [] if not blank(r.get(via))}
            if pool:
                pools[name] = pool
        return pools
    except Exception:
        logger.exception("row_verifier: could not read the parent values of %s", screen_id)
        return {}


async def load_pushed_keys(screen_id: str | None, screen: str, names: list[str]) -> dict[str, set[str]]:
    if not names:
        return {}
    try:
        from service.postgres_client import get_pool
        from service.profile_db import screen_key
        keys = [screen_key(screen_id, screen)]
        if screen and screen.strip().upper() not in keys:
            keys.append(screen.strip().upper())
        async with get_pool().acquire() as conn:
            found = await conn.fetch(
                "SELECT field_name, value_norm FROM ddpa_used_keys WHERE screen_key = ANY($1::text[]) "
                "AND field_name = ANY($2::text[]) AND source IN ('pushed', 'apm_duplicate')",
                keys, names,
            )
        out: dict[str, set[str]] = {}
        for r in found:
            out.setdefault(r["field_name"], set()).add(r["value_norm"])
        return out
    except Exception:
        logger.exception("row_verifier: could not read the pushed keys of %s", screen)
        return {}


async def universe_changes(profile_id: str | None, screen: str, fields: list[dict], rows: list[dict]) -> dict[int, list[tuple[str, object]]]:
    if not profile_id:
        return {}
    try:
        from service import consistency_check, entity_registry, relationship_planner
        stored = await entity_registry._load(profile_id)
        pools = {t: slot["records"] for t, slot in stored.items() if slot.get("records")}
        if not pools:
            return {}
        master = relationship_planner.entity_master(screen, fields)
        groups = relationship_planner.entity_bindings(fields, screen, master=master)
        if not groups:
            return {}
        checker = consistency_check.Checker()
        checker.seed_universe(pools)
        work = [dict(r.get("data") or {}) for r in rows]
        checker.check_screen(screen, fields, work, groups, pools)
        out: dict[int, list[tuple[str, object]]] = {}
        for i, (orig, new) in enumerate(zip(rows, work)):
            before = orig.get("data") or {}
            for k, v in new.items():
                if str(before.get(k, "")) != str(v):
                    out.setdefault(i, []).append((k, v))
        return out
    except Exception:
        logger.exception("row_verifier: could not compare %s with the connected universe", screen)
        return {}


def suggestion_ok(field: dict | None, value) -> bool:
    if field is None or value is None:
        return False
    return not any(x["severity"] == "error" for x in cell_issues(field, value))


def merge_agent(results: list[list[dict]], agent_issues: list[dict], by_name: dict[str, dict]) -> int:
    added = 0
    for a in agent_issues:
        i, name = a.get("row"), a.get("field")
        if not isinstance(i, int) or not 0 <= i < len(results):
            continue
        f = by_name.get(name) if name else None
        suggestion = a.get("suggestion")
        if suggestion is not None and not suggestion_ok(f, suggestion):
            suggestion = None
        existing = next((x for x in results[i] if x["field"] == name and x["source"] != "agent"), None)
        if existing is not None:
            if existing["suggestion"] is None and suggestion is not None:
                existing["suggestion"] = suggestion
                existing["source"] = "rules+agent"
                added += 1
            continue
        if any(x["field"] == name and x["source"] == "agent" for x in results[i]):
            continue
        results[i].append(issue(name, "warning", "plausibility", str(a.get("message") or "Looks unusual."), suggestion, "agent"))
        added += 1
    return added


async def verify(
    *,
    profile_id: str | None,
    module: str | None,
    screen: str,
    screen_id: str | None,
    fields: list[dict],
    rows: list[dict],
    domain: str | None = None,
    geography: str | None = None,
    use_agent: bool = True,
) -> dict:
    notes: list[str] = []
    fields = await load_fields(screen_id, [f for f in fields if isinstance(f, dict)])
    if not fields:
        notes.append("This screen's field rules were not available, so only the checks that need no field rules were run.")
    by_name = {field_name(f): f for f in fields if field_name(f)}

    parent_pools = await load_parent_pools(profile_id, screen_id, fields)
    id_names = [n for n, _ in identifier_fields(fields)]
    pushed_keys = await load_pushed_keys(screen_id, screen, id_names) if any(r.get("edited") and not r.get("pushed") for r in rows) else {}

    results = check_rows(fields, rows, parent_pools, pushed_keys)

    for i, changes in (await universe_changes(profile_id, screen, fields, rows)).items():
        for name, new in changes:
            old = (rows[i].get("data") or {}).get(name)
            if any(x["field"] == name for x in results[i]):
                continue
            results[i].append(issue(
                name, "warning", "entity_mismatch",
                f"'{old}' does not match the connected record this row refers to (the same code, name, department or branch must be the same on every screen).",
                new, "universe",
            ))

    agent_used = False
    if use_agent:
        problem = [i for i, x in enumerate(results) if x]
        edited = [i for i, r in enumerate(rows) if r.get("edited")]
        chosen: list[int] = []
        for i in problem + edited:
            if i not in chosen:
                chosen.append(i)
        for i in range(len(rows)):
            if len(chosen) >= min(MAX_AGENT_ROWS, len(problem) + len(edited) + SAMPLE_ROWS):
                break
            if i not in chosen:
                chosen.append(i)
        chosen = chosen[:MAX_AGENT_ROWS]
        if chosen:
            try:
                from Agents import row_verifier_agent
                payload_rows = [{"index": i, "data": rows[i].get("data") or {}, "edited": bool(rows[i].get("edited")), "issues": [
                    {"field": x["field"], "message": x["message"], "has_suggestion": x["suggestion"] is not None} for x in results[i]
                ]} for i in chosen]
                agent_issues = await row_verifier_agent.review(
                    module=module, screen=screen, domain=domain, geography=geography, fields=fields, rows=payload_rows,
                )
                agent_used = True
                merge_agent(results, agent_issues, by_name)
                if len(rows) > len(chosen):
                    notes.append(f"The agent read {len(chosen)} of {len(rows)} rows (every row with a problem, every edited row, and a sample). All {len(rows)} rows went through the rule checks.")
            except Exception:
                logger.exception("row_verifier: the verifying agent failed for %s", screen)
                notes.append("The verifying agent could not be reached, so only the rule checks were run.")

    out_rows = []
    counts = {"ok": 0, "warn": 0, "block": 0}
    for i, r in enumerate(rows):
        status = status_of(results[i])
        counts[status] += 1
        out_rows.append({"index": i, "row_id": r.get("row_id"), "status": status, "issues": results[i]})
    return {
        "ok": counts["ok"], "warn": counts["warn"], "block": counts["block"],
        "can_push": counts["block"] == 0, "rows": out_rows, "agent_used": agent_used, "notes": notes,
    }