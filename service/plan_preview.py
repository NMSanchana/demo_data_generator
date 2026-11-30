"""
"What will happen" for each screen of a Generate, worked out before anything is generated (no LLM, no writing).

  New version  : Customer: currently v2, 120 rows -> will create v3
  Add rows     : Customer: currently v2, 120 rows -> will add rows to v2 (120 -> 170)
  No data yet  : Customer: no data yet -> will create v1
  Related screen already stored: Company: reuse v1 (10 rows), not generated again

It follows the same relationship plan as /plan (parents first, missing parents added, stored parents reused) and
reads each screen's current version from the profile's own database (service/run_store.py).
"""

import logging

from models import PlanNotice, PlanPreviewRequest, PlanPreviewResponse, PlanPreviewScreen
from service import kms_catalog, relationship_planner, run_store

logger = logging.getLogger(__name__)

DEFAULT_ROWS = 20          # same default the generator uses when no row count is given
PARENT_ROWS_CAP = 20       # an auto-added parent never gets more rows than this (see main.py)


def _rows(n: int) -> str:
    return f"{n} row" + ("" if n == 1 else "s")


async def build_preview(req: PlanPreviewRequest) -> PlanPreviewResponse:
    default_rows = req.row_count or DEFAULT_ROWS
    unresolved: list[str] = []
    selected: dict[str, int] = {}        # SCREEN_ID -> rows asked for
    for feat in req.features:
        for template in feat.data_templates:
            hit = await kms_catalog.lookup_screen(template)
            if hit is None or hit.get("generatable") is False:
                unresolved.append(template)
                continue
            sid = str(hit["screen_id"]).upper()
            selected.setdefault(sid, feat.row_count or default_rows)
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

    screens: list[PlanPreviewScreen] = []
    for sid in plan["order"]:
        name = names.get(sid, sid)
        state = states.get(sid)
        cur_v = state["version_no"] if state else None
        cur_rows = state["row_count"] if state else 0
        is_added = sid in added
        rows = min(default_rows, PARENT_ROWS_CAP) if is_added else selected.get(sid, default_rows)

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