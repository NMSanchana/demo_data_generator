import json
import logging

from Agents.data_generator_agent import _ask_llm_json, _load_prompt
from Agents.llm import get_client, get_model
from Agents.row_verifier_agent import _field_brief
from service import row_verifier

logger = logging.getLogger(__name__)

MAX_TURNS = 6
MAX_DRAFT = 100
BATCH = 20
MAX_ROWS_SHOWN = 50
MAX_HISTORY = 12

TOOLS = [
    {"type": "function", "function": {
        "name": "get_screen_schema", "description": "The screen's fields (label, type, required, max length, allowed options) and how many rows it has.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_rows", "description": "Read rows by number (1 = first). Give rows, or start and end, or field and contains to find rows whose field contains a text. At most 50 rows are returned.",
        "parameters": {"type": "object", "properties": {
            "rows": {"type": "array", "items": {"type": "integer"}},
            "start": {"type": "integer"}, "end": {"type": "integer"},
            "field": {"type": "string"}, "contains": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "verify_rows", "description": "Run the rule checks on rows (all rows when none are given) and return the problems with suggested fixes.",
        "parameters": {"type": "object", "properties": {"rows": {"type": "array", "items": {"type": "integer"}}}}}},
    {"type": "function", "function": {
        "name": "edit_rows", "description": "Propose changing cells. Each edit names a row number and the fields to set. Nothing is changed until the person applies it.",
        "parameters": {"type": "object", "properties": {
            "edits": {"type": "array", "items": {"type": "object", "properties": {
                "row": {"type": "integer"}, "set": {"type": "object", "additionalProperties": True}}, "required": ["row", "set"]}},
            "reason": {"type": "string"}}, "required": ["edits"]}}},
    {"type": "function", "function": {
        "name": "add_rows", "description": "Propose adding new rows at the end. The rows are written for you from the instruction.",
        "parameters": {"type": "object", "properties": {
            "count": {"type": "integer"}, "instruction": {"type": "string"}, "reason": {"type": "string"}}, "required": ["count", "instruction"]}}},
    {"type": "function", "function": {
        "name": "delete_rows", "description": "Propose deleting rows by number.",
        "parameters": {"type": "object", "properties": {
            "rows": {"type": "array", "items": {"type": "integer"}}, "reason": {"type": "string"}}, "required": ["rows"]}}},
    {"type": "function", "function": {
        "name": "regenerate_screen", "description": "Propose replacing ALL rows of this screen with newly written rows that follow the instruction.",
        "parameters": {"type": "object", "properties": {
            "instruction": {"type": "string"}, "count": {"type": "integer"}, "reason": {"type": "string"}}, "required": ["instruction"]}}},
    {"type": "function", "function": {
        "name": "start_over", "description": "Propose discarding this result and returning to the setup step to generate everything again.",
        "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}}}},
]


def _names(state: dict) -> list[str]:
    return [row_verifier.field_name(f) for f in state["fields"] if row_verifier.field_name(f)]


def _clean_row(raw: dict, names: list[str]) -> dict:
    return {n: ("" if raw.get(n) is None else raw.get(n)) for n in names}


def _numbers(value, total: int) -> list[int]:
    out: list[int] = []
    for v in value or []:
        if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= total and v not in out:
            out.append(v)
    return out


async def _check(state: dict, rows: list[dict]) -> dict:
    return await row_verifier.verify(
        profile_id=state["profile_id"], module=state["module"], screen=state["screen"], screen_id=state["screen_id"],
        fields=state["fields"], rows=[{"data": r, "edited": False} for r in rows], use_agent=False,
    )


async def draft_rows(state: dict, instruction: str, count: int, replace: bool) -> list[dict]:
    fields = state["fields"]
    names = _names(state)
    existing = [] if replace else [dict(r) for r in state["rows"]]
    examples = [dict(r) for r in state["rows"][:5]]
    id_names = [n for n, _ in row_verifier.identifier_fields(fields)]
    drafted: list[dict] = []
    attempts = 0
    while len(drafted) < count and attempts < 4:
        need = min(BATCH, count - len(drafted) + (2 if attempts else 0))
        used = {n: [str(r.get(n)) for r in existing + drafted if r.get(n) not in (None, "")][-200:] for n in id_names}
        payload = {
            "screen": state["screen"], "module": state["module"], "domain": state["domain"], "geography": state["geography"],
            "fields": [_field_brief(f) for f in fields if row_verifier.field_name(f)],
            "examples": examples, "instruction": instruction, "count": need, "used": used,
        }
        result = await _ask_llm_json(_load_prompt("data_assistant_draft_prompt.txt"), json.dumps(payload, default=str), temperature=0.7)
        attempts += 1
        batch = [_clean_row(r, names) for r in (result.get("rows") or []) if isinstance(r, dict)]
        if not batch:
            continue
        base = len(existing) + len(drafted)
        for _ in range(2):
            report = await _check(state, existing + drafted + batch)
            changed = False
            for res in report["rows"]:
                if res["index"] < base:
                    continue
                row = batch[res["index"] - base]
                done: set[str] = set()
                for issue in sorted(res["issues"], key=lambda x: x["severity"] != "error"):
                    f = issue["field"]
                    if f and f not in done and issue["suggestion"] is not None:
                        row[f] = issue["suggestion"]
                        done.add(f)
                        changed = True
            if not changed:
                break
        final = await _check(state, existing + drafted + batch)
        blocked = {r["index"] - base for r in final["rows"] if r["index"] >= base and r["status"] == "block"}
        drafted += [r for i, r in enumerate(batch) if i not in blocked]
    return drafted[:count]


def _record(state: dict, action: dict) -> None:
    state["actions"].append(action)


async def _tool(state: dict, name: str, args: dict) -> dict:
    rows, total = state["rows"], len(state["rows"])
    if name == "get_screen_schema":
        return {"screen": state["screen"], "rows_total": state["rows_total"], "rows_in_context": total,
                "fields": [_field_brief(f) for f in state["fields"] if row_verifier.field_name(f)]}

    if name == "get_rows":
        picked: list[int] = _numbers(args.get("rows"), total)
        if not picked and isinstance(args.get("field"), str) and args.get("contains") is not None:
            needle = str(args["contains"]).casefold()
            picked = [i + 1 for i, r in enumerate(rows) if needle in str(r.get(args["field"], "")).casefold()]
        if not picked:
            start = max(1, int(args.get("start") or 1))
            end = min(total, int(args.get("end") or start + MAX_ROWS_SHOWN - 1))
            picked = list(range(start, end + 1))
        picked = picked[:MAX_ROWS_SHOWN]
        return {"rows": [{"row": n, "data": rows[n - 1]} for n in picked], "rows_total": state["rows_total"]}

    if name == "verify_rows":
        picked = _numbers(args.get("rows"), total)
        report = await _check(state, rows)
        out = []
        for r in report["rows"]:
            if picked and (r["index"] + 1) not in picked:
                continue
            if r["issues"]:
                out.append({"row": r["index"] + 1, "status": r["status"], "issues": [
                    {"field": i["field"], "severity": i["severity"], "message": i["message"], "suggestion": i["suggestion"]} for i in r["issues"]]})
        return {"rows_with_problems": out[:30], "blocked": report["block"], "warnings": report["warn"], "ok": report["ok"]}

    if name == "edit_rows":
        by_name = {row_verifier.field_name(f): f for f in state["fields"] if row_verifier.field_name(f)}
        good, rejected = [], []
        for e in args.get("edits") or []:
            n = e.get("row")
            if not isinstance(n, int) or not 1 <= n <= total:
                rejected.append({"row": n, "reason": "There is no such row."})
                continue
            if not isinstance(e.get("set"), dict) or not e["set"]:
                rejected.append({"row": n, "reason": "Nothing to set."})
                continue
            keep, before = {}, {}
            for field, value in e["set"].items():
                if field not in by_name:
                    rejected.append({"row": n, "field": field, "reason": "No such field."})
                    continue
                errors = [i for i in row_verifier.cell_issues(by_name[field], value) if i["severity"] == "error"]
                if errors:
                    rejected.append({"row": n, "field": field, "reason": errors[0]["message"]})
                    continue
                keep[field] = value
                before[field] = rows[n - 1].get(field)
            if keep:
                good.append({"row": n, "set": keep, "before": before})
        if good:
            cells = sum(len(g["set"]) for g in good)
            _record(state, {"type": "edit_rows", "title": f"Change {cells} cell{'s' if cells != 1 else ''} in {len(good)} row{'s' if len(good) != 1 else ''}",
                            "reason": args.get("reason") or "", "edits": good})
        return {"proposed_edits": len(good), "rejected": rejected}

    if name in ("add_rows", "regenerate_screen"):
        replace = name == "regenerate_screen"
        count = args.get("count")
        count = count if isinstance(count, int) and count > 0 else (state["rows_total"] if replace and state["rows_total"] else 10)
        wanted = count
        count = min(count, MAX_DRAFT)
        instruction = str(args.get("instruction") or "").strip()
        if not instruction:
            return {"error": "Give an instruction that says what kind of rows to write."}
        drafted = await draft_rows(state, instruction, count, replace)
        if not drafted:
            return {"error": "No valid rows could be written for this instruction. Ask the person to be more specific."}
        note = f" (limited to {MAX_DRAFT} rows per request)" if wanted > MAX_DRAFT else ""
        if replace:
            _record(state, {"type": "replace_rows", "title": f"Replace all rows with {len(drafted)} new row{'s' if len(drafted) != 1 else ''}",
                            "reason": args.get("reason") or instruction, "rows": drafted, "count": len(drafted)})
        else:
            _record(state, {"type": "add_rows", "title": f"Add {len(drafted)} new row{'s' if len(drafted) != 1 else ''}",
                            "reason": args.get("reason") or instruction, "rows": drafted, "count": len(drafted)})
        return {"written": len(drafted), "asked": wanted, "note": note.strip(), "first_row": drafted[0]}

    if name == "delete_rows":
        picked = _numbers(args.get("rows"), total)
        if not picked:
            return {"error": "None of those row numbers exist."}
        _record(state, {"type": "delete_rows", "title": f"Delete {len(picked)} row{'s' if len(picked) != 1 else ''}",
                        "reason": args.get("reason") or "", "row_numbers": picked})
        return {"proposed_deletes": picked}

    if name == "start_over":
        _record(state, {"type": "start_over", "title": "Start over from the setup step",
                        "reason": args.get("reason") or "", })
        return {"proposed": "start_over"}

    return {"error": f"Unknown tool {name}."}


def _context_text(state: dict) -> str:
    brief = {
        "screen": state["screen"], "module": state["module"], "domain": state["domain"], "geography": state["geography"],
        "dimensions": state["dimensions"], "rows_total": state["rows_total"], "rows_in_context": len(state["rows"]),
        "selected_rows": state["selected"], "locked_rows_saved_in_apm": state["locked"],
        "fields": [_field_brief(f) for f in state["fields"] if row_verifier.field_name(f)],
    }
    return "Context (JSON):\n" + json.dumps(brief, default=str)


async def chat(
    *, profile_id, module, screen, screen_id, fields: list[dict], rows: list[dict], rows_total: int, selected: list[int],
    locked: list[int], domain, geography, dimensions: list[dict], messages: list[dict],
) -> dict:
    fields = await row_verifier.load_fields(screen_id, [f for f in fields if isinstance(f, dict)])
    state = {
        "profile_id": profile_id, "module": module, "screen": screen, "screen_id": screen_id, "fields": fields, "rows": rows,
        "rows_total": max(rows_total, len(rows)), "selected": selected, "locked": locked, "domain": domain, "geography": geography,
        "dimensions": dimensions, "actions": [],
    }
    convo: list[dict] = [{"role": "system", "content": _load_prompt("data_assistant_prompt.txt") + "\n\n" + _context_text(state)}]
    for m in messages[-MAX_HISTORY:]:
        if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip():
            convo.append({"role": m["role"], "content": str(m["content"])})

    client = get_client()
    reply = ""
    for _ in range(MAX_TURNS):
        response = await client.chat.completions.create(model=get_model(), messages=convo, tools=TOOLS, tool_choice="auto", temperature=0.2)
        msg = response.choices[0].message
        if not msg.tool_calls:
            reply = (msg.content or "").strip()
            break
        convo.append(msg.model_dump(exclude_none=True))
        for call in msg.tool_calls:
            try:
                args = json.loads(call.function.arguments or "{}")
                result = await _tool(state, call.function.name, args if isinstance(args, dict) else {})
            except Exception as e:
                logger.exception("data_assistant: tool %s failed", call.function.name)
                result = {"error": f"The tool failed: {e}"}
            convo.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, default=str)[:12000]})
    if not reply:
        reply = "I looked at the data but could not finish. Please ask again, a little more specifically." if not state["actions"] else "Here is what I propose."
    return {"reply": reply, "actions": state["actions"]}