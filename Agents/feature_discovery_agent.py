"""Feature Discovery agent.

The rule-based extractor (service/screen_features.py) turns what PIE knows about a screen into data features. PIE is
thin for some screens, so this agent is asked (only on request) to add the further ways the demo data of the screen
can vary, in the extreme detail a demo needs.

It only ADDS features. It never changes the real options or fields: every field it names must exist on the screen and
anything it returns about a field that does not exist is dropped. If the model call fails, nothing is added and the
caller says so.
"""
import json
import logging
import re

from Agents.data_generator_agent import _ask_llm_json, _load_prompt

logger = logging.getLogger(__name__)

ALLOWED_KINDS = {
    "dropdown_options", "option_combination", "status_lifecycle", "currency_variants", "language_variants",
    "geography_variants", "name_styles", "regional_formats", "date_range", "numeric_range", "flag_toggle",
    "parent_link", "hierarchy_levels", "child_rows", "optional_section", "completeness", "conditional_rule",
    "calculated_field", "validation_boundary", "text_length", "volume_pattern", "scenario",
}
MAX_FEATURES = 25


def _clip(text: object, n: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:n]


def _compact_fields(detail: dict) -> list[dict]:
    out = []
    for f in detail.get("fields") or []:
        if f.get("system") or f.get("visible") is False:
            continue
        fk = (f.get("database") or {}).get("foreignKey") or (f.get("database") or {}).get("lookupDisplay") or {}
        out.append({
            "field_name": f.get("name"),
            "label": f.get("label"),
            "section": f.get("section"),
            "type": f.get("type", {}).get("ui") or f.get("type", {}).get("form") or f.get("type", {}).get("database"),
            "required": bool((f.get("mandatory") or {}).get("required")),
            "options": (f.get("allowedValues") or [])[:25],
            "options_total": f.get("allowedValuesTotal") or 0,
            "points_at": fk.get("table") or None,
            "max_length": (f.get("maxLength") or {}).get("form") or (f.get("maxLength") or {}).get("database"),
        })
    return out[:120]


def _clean(raw: object, known_fields: set[str], existing_titles: set[str]) -> list[dict]:
    if not isinstance(raw, list):
        return []
    cleaned: list[dict] = []
    seen = set(existing_titles)
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = _clip(item.get("title"), 140)
        if not title or title.casefold() in seen:
            continue
        kind = str(item.get("kind") or "scenario").strip()
        if kind not in ALLOWED_KINDS:
            kind = "scenario"
        fields = [str(x) for x in (item.get("fields") or []) if str(x) in known_fields]
        variants = [_clip(v, 160) for v in (item.get("variants") or []) if _clip(v, 160)][:12]
        examples = [_clip(v, 160) for v in (item.get("examples") or []) if _clip(v, 160)][:5]
        if not variants:
            continue
        seen.add(title.casefold())
        cleaned.append({
            "kind": kind, "title": title, "description": _clip(item.get("description"), 400),
            "fields": fields, "variants": variants, "examples": examples,
        })
        if len(cleaned) >= MAX_FEATURES:
            break
    return cleaned


async def discover_features(detail: dict, existing_titles: list[str]) -> tuple[list[dict] | None, str | None]:
    """(features, None) on success (the list can be empty), (None, reason) when the model could not be used."""
    screen = detail.get("screen") or {}
    known = {f.get("name") for f in detail.get("fields") or [] if f.get("name")}
    message = json.dumps({
        "screen": {
            "id": screen.get("screenId"), "name": screen.get("screenName"), "module": screen.get("moduleName") or screen.get("module"),
            "category": screen.get("category"), "summary": _clip(screen.get("aiSummary") or screen.get("description"), 600),
        },
        "sections": [{"name": s.get("name"), "mandatory": s.get("mandatory")} for s in (detail.get("sections") or [])][:15],
        "fields": _compact_fields(detail),
        "existing_titles": existing_titles,
    })
    result = await _ask_llm_json(_load_prompt("feature_discovery_prompt.txt"), message, temperature=0.4)
    if "error" in result:
        logger.warning("discover_features: model call failed for %s: %s", screen.get("screenId"), result["error"])
        return None, str(result["error"])
    return _clean(result.get("features"), known, {t.casefold() for t in existing_titles}), None