"""
Option Planner agent -- first step of the per-screen pipeline.

It looks at the screen's dropdown fields (the real option lists PIE holds) and the fields that point at other screens, and
decides which combinations of options cannot exist in the real business. Then it hands over a row-by-row assignment: which
option / parent value each row must carry so that every option, every combination and every parent value is used.

The agent supplies the judgement (which combinations are impossible). The counting (which rows, how many) is
service/option_plan.py, because a language model miscounts at 100+ rows. If the model call fails the plan is still made,
just without exclusions.

It also notes how the screen's amounts follow each row's currency (service/locale_rules.py); the Option Reviewer converts
them once the rows are final.
"""

import json
import logging
import os

from Agents.data_generator_agent import _ask_llm_json_cached, _load_prompt
from service import locale_rules, option_plan

logger = logging.getLogger(__name__)

MAX_OPTIONS_SHOWN = 40
MAX_FIELDS_FOR_EXCLUSIONS = 12  # a screen with more option fields than this is covered pair by pair; no exclusions are asked


def _exclusions_enabled() -> bool:
    return (os.getenv("OPTION_PLANNER_EXCLUSIONS", "true").strip().lower() not in ("0", "false", "no", "off"))


async def _ask_exclusions(state: dict, combination: list[dict]) -> list[dict]:
    payload = {
        "module": state.get("module"),
        "screen": state.get("screen"),
        "fields": [
            {"field": c["name"], "label": c["label"], "options": c["options"][:MAX_OPTIONS_SHOWN]}
            for c in combination
        ],
    }
    # temperature 0: the same module, screen and option lists always give the same rules, so they are asked only once
    result = await _ask_llm_json_cached(
        "option_exclusions", _load_prompt("option_planner_prompt.txt"), json.dumps(payload), temperature=0.0,
        stage="Option planner", valid=lambda r: isinstance(r.get("exclude"), list),
    )
    if "error" in result:
        logger.warning("option_planner: model call failed, planning without exclusions: %s", result["error"])
        return []

    by_name = {c["name"]: {o.casefold(): o for o in c["options"]} for c in combination}
    clean: list[dict] = []
    for e in (result.get("exclude") or [])[:40]:
        if not isinstance(e, dict):
            continue
        fixed: dict = {}
        for k, v in e.items():
            canon = by_name.get(k, {}).get(str(v).strip().casefold())
            if canon is not None:
                fixed[k] = canon
        if len(fixed) >= 2 and len(fixed) == len(e):
            clean.append(fixed)
    if clean:
        logger.info("option_planner: %d impossible combination rule(s) for %s (%s)", len(clean), state.get("screen"), result.get("reason"))
    return clean


async def option_planner_node(state: dict) -> dict:
    fields = state.get("generated_fields") or []
    parent_values = state.get("parent_values") or {}
    requested = state.get("row_count") or None      # None = the user gave no number: the volume planner decides (auto)
    volume_mode = state.get("volume_mode") or "at_least"
    seed_rows = state.get("seed_rows") or None
    existing_total = (state.get("existing_total") or 0) if state.get("existing_rows") else 0
    self_parents = state.get("self_parent_fields") or {}

    analysis = option_plan.analyse(fields, parent_values)
    exclude: list[dict] = []
    if _exclusions_enabled() and 2 <= len(analysis["combination"]) <= MAX_FIELDS_FOR_EXCLUSIONS and not seed_rows and not existing_total:
        exclude = await _ask_exclusions(state, analysis["combination"])

    plan = option_plan.plan_assignments(
        fields, parent_values,
        requested=requested, exclude=exclude,
        seed=f"{state.get('module')}|{state.get('screen')}",
        existing_total=existing_total, seed_rows=seed_rows,
        volume_mode=volume_mode, case_floor=int(state.get("case_floor") or 0), case_text=state.get("case_text") or "",
        preferred=locale_rules.preferred(state.get("profile_rules")),
    )
    plan["seeds"] = list(seed_rows) if seed_rows else None
    plan["self_parents"] = dict(self_parents)
    plan["currency"] = locale_rules.screen_currency(
        fields, state.get("profile_rules"), state.get("apm_type_hints"), state.get("currency_aliases"), seeds=plan["seeds"],
    )

    nothing = (
        not any(plan["assignments"]) and not seed_rows and not self_parents and not plan["raised_from"] and not plan["currency"]
    )
    if nothing:
        # no option plan, but the row count is still the volume planner's (auto mode has no number of its own)
        return {"option_plan": None, "row_count": plan["row_count"], "volume": plan["volume"]}

    logger.info(
        "option_planner: %s -> %d row(s) (requested %s, %s), mode=%s, %d combination field(s)",
        state.get("screen"), plan["row_count"], requested or "auto", plan["volume"]["mode"], plan["mode"], len(plan["combination_fields"]),
    )
    return {"option_plan": plan, "row_count": plan["row_count"], "volume": plan["volume"], "review_round": 0}