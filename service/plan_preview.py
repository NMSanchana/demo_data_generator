"""
"What will happen" for each screen of a Generate, worked out before anything is generated (no LLM, no writing).

  New version  : Customer: currently v2, 120 rows -> will create v3
  Add rows     : Customer: currently v2, 120 rows -> will add rows to v2 (120 -> 170)
  No data yet  : Customer: no data yet -> will create v1
  Related screen already stored: Company: reuse v1 (10 rows), not generated again

It follows the same relationship plan as /plan (parents first, missing parents added, stored parents reused) and
reads each screen's current version from the profile's own database (service/run_store.py).

How many rows each screen gets, and why, comes from service/volume_planner.py (the same rules the generator uses). Here
it is an ESTIMATE worked out from the screen's feature catalog (service/screen_features.py): the generator counts again
with the real fields, so a number can differ a little.

What the profile's dimensions change on each screen (currency, language, country) comes from service/locale_rules.py, read
from the screen's KMS fields. A screen KMS has no fields for simply shows none.
"""

import asyncio
import logging

from models import PlanNotice, PlanPreviewRequest, PlanPreviewResponse, PlanPreviewScreen
from service import feature_resolver, kms_catalog, locale_rules, relationship_planner, run_store, volume_planner
from tools.schema_parser import classify_fields

logger = logging.getLogger(__name__)


def _rows(n: int) -> str:
    return f"{n} row" + ("" if n == 1 else "s")


async def _effects(screen_id: str, rules: dict) -> list[str]:
    try:
        mapping = await feature_resolver.resolve_feature_screen(screen_id)
        kms_fields = mapping.get("kms_fields") if mapping.get("ok") else None
        return locale_rules.screen_effects(classify_fields(kms_fields), rules) if kms_fields else []
    except Exception as e:  # noqa: BLE001 -- the preview must never fail because of this extra
        logger.warning("plan_preview: dimension effects of %s not available (%s)", screen_id, e)
        return []


async def build_preview(req: PlanPreviewRequest) -> PlanPreviewResponse:
    unresolved: list[str] = []
    selected: dict[str, int | None] = {}        # SCREEN_ID -> rows asked for (None = Auto)
    for feat in req.features:
        for template in feat.data_templates:
            hit = await kms_catalog.lookup_screen(template)
            if hit is None or hit.get("generatable") is False:
                unresolved.append(template)
                continue
            sid = str(hit["screen_id"]).upper()
            selected.setdefault(sid, feat.row_count or req.row_count or None)
    if not selected:
        return PlanPreviewResponse(mode=req.mode, unresolved=unresolved)

    stored_info = await run_store.stored_screen_info(req.profile_id)
    stored = {sid: v["version_no"] for sid, v in stored_info.items()}
    stored_rows = {sid: v["row_count"] for sid, v in stored_info.items()}
    plan = await relationship_planner.build_plan(list(selected), auto_add=req.auto_add_parents, stored=stored)
    names = plan["names"]
    added = set(plan["auto_add"])
    reused_ids = {l["parent"] for l in plan["links"] if l["status"] == "reused"}

    # what each screen of the run has right now (next version number included)
    states = await run_store.get_screen_current_state(req.profile_id, list(plan["order"]) + sorted(reused_ids))

    rules = locale_rules.profile_rules([d.model_dump() for d in req.dimensions], req.geography)
    size_floor, size_text = locale_rules.size_floor(rules, volume_planner.auto_floor())

    # rows per screen and the reason, all screens at once (each reads the cached feature catalog)
    async def _volume(sid: str) -> dict:
        state = states.get(sid)
        is_added = sid in added
        asked = volume_planner.parent_rows(req.row_count) if is_added else selected.get(sid)
        existing = (state["row_count"] if state else 0) if (req.mode == "add" and state and not is_added) else 0
        return await volume_planner.preview(
            sid, requested=asked, mode=req.volume_mode, existing_total=existing, size_floor=size_floor, size_text=size_text,
        )

    volumes = dict(zip(plan["order"], await asyncio.gather(*[_volume(sid) for sid in plan["order"]])))
    effects = dict(zip(plan["order"], await asyncio.gather(*[_effects(sid, rules) for sid in plan["order"]])))

    screens: list[PlanPreviewScreen] = []
    for sid in plan["order"]:
        name = names.get(sid, sid)
        state = states.get(sid)
        cur_v = state["version_no"] if state else None
        cur_rows = state["row_count"] if state else 0
        is_added = sid in added
        vol = volumes[sid]
        rows = vol["rows"]

        if req.mode == "add" and state and not is_added:
            action, target = "add_rows", cur_v
            text = f"{name}: currently v{cur_v}, {_rows(cur_rows)} \u2192 will add rows to v{cur_v} ({cur_rows} \u2192 {cur_rows + rows})"
            after = cur_rows + rows
        elif state and not is_added:
            action, target = "new_version", state["next_version_no"]
            text = f"{name}: currently v{cur_v}, {_rows(cur_rows)} \u2192 will create v{target}"
            after = rows
        else:
            action, target = "first_version", 1
            text = f"{name}: no data yet \u2192 will create v1" + (" (added automatically: another screen needs it)" if is_added else "")
            after = rows
        screens.append(PlanPreviewScreen(
            screen_id=sid, name=name, auto_added=is_added, action=action, current_version=cur_v, current_rows=cur_rows,
            target_version=target, rows_to_add=rows, rows_after=after, text=text,
            rows_reason=vol["reason"],
            rows_requested=vol["requested"], rows_estimated=True,
            dimension_effects=effects[sid],
        ))

    for sid in sorted(reused_ids, key=lambda s: names.get(s, s)):
        name = names.get(sid, sid)
        v, n = stored.get(sid), stored_rows.get(sid, 0)
        screens.append(PlanPreviewScreen(
            screen_id=sid, name=name, action="reuse", current_version=v, current_rows=n, target_version=None,
            rows_to_add=0, rows_after=n, text=f"{name}: reuse v{v} ({_rows(n)}), not generated again",
        ))

    notices = [PlanNotice(**n) for n in relationship_planner.describe_plan(plan, stored, stored_rows)]
    return PlanPreviewResponse(mode=req.mode, screens=screens, notices=notices, unresolved=unresolved)