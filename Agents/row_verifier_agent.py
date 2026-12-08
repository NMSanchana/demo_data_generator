import json
import logging

from Agents.data_generator_agent import _ask_llm_json, _load_prompt

logger = logging.getLogger(__name__)

MAX_OPTIONS_SHOWN = 30


def _field_brief(f: dict) -> dict:
    options = f.get("options") or []
    labels = [str(o.get("label")) if isinstance(o, dict) else str(o) for o in options][:MAX_OPTIONS_SHOWN]
    if not labels:
        labels = [str(a) for a in (f.get("allowed_values") or [])][:MAX_OPTIONS_SHOWN]
    brief = {
        "field": f.get("field_name") or f.get("name"),
        "label": f.get("label"),
        "type": f.get("data_type"),
        "required": bool(f.get("required")),
        "max_length": f.get("max_length"),
        "options": labels or None,
    }
    return {k: v for k, v in brief.items() if v not in (None, "", [])}


async def review(*, module, screen, domain, geography, fields: list[dict], rows: list[dict]) -> list[dict]:
    payload = {
        "module": module,
        "screen": screen,
        "domain": domain,
        "geography": geography,
        "fields": [_field_brief(f) for f in fields if (f.get("field_name") or f.get("name"))],
        "rows": rows,
    }
    result = await _ask_llm_json(_load_prompt("row_verifier_prompt.txt"), json.dumps(payload, default=str), temperature=0.0)
    if "error" in result:
        raise RuntimeError(result["error"])

    valid_rows = {r["index"] for r in rows}
    valid_fields = {p["field"] for p in payload["fields"]}
    clean: list[dict] = []
    for item in (result.get("issues") or [])[:200]:
        if not isinstance(item, dict):
            continue
        idx, name, message = item.get("row"), item.get("field"), item.get("message")
        if not isinstance(idx, int) or idx not in valid_rows:
            continue
        if name is not None and name not in valid_fields:
            continue
        if not isinstance(message, str) or not message.strip():
            continue
        suggestion = item.get("suggestion")
        if suggestion is not None and not isinstance(suggestion, (str, int, float, bool)):
            suggestion = None
        clean.append({"row": idx, "field": name, "message": message.strip()[:300], "suggestion": suggestion})
    logger.info("row_verifier_agent: %d finding(s) for %s", len(clean), screen)
    return clean