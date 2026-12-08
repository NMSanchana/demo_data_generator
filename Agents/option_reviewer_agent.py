"""
Option Reviewer agent -- checks the generated rows against the Option Planner's plan.

  option_reviewer_node       Compares every row with its assignment. Rows that did not carry their assigned option / parent
                             value are sent back to the generator (regenerate_flagged_node) for up to OPTION_REVIEW_ROUNDS
                             rounds, and ONLY those rows are redone. After the last round a cell that is still wrong is
                             corrected in place, the hierarchy fields (Parent) are linked to earlier rows, and the
                             coverage lines shown under the screen are written ("Nature 6/6").
  regenerate_flagged_node    Asks the data generator for the flagged rows again.

The comparison itself is plain counting (service/option_plan.py), because a model miscounts at 100+ rows.
"""

import logging
import os

from Agents.data_generator_agent import regenerate_rows
from service import locale_rules, option_plan

logger = logging.getLogger(__name__)


def max_rounds() -> int:
    try:
        return max(0, int(os.getenv("OPTION_REVIEW_ROUNDS", "2")))
    except ValueError:
        return 2


def _seed_misses(rows: list[dict], plan: dict) -> list[int]:
    """Rows of a fixed master set (the currency master) whose record is not in the row at all."""
    seeds = plan.get("seeds") or []
    bad = []
    for i, s in enumerate(seeds):
        if i >= len(rows):
            break
        cells = {option_plan.norm_value(v) for v in rows[i].values()}
        if option_plan.norm_value(s["code"]) not in cells:
            bad.append(i)
    return bad


async def option_reviewer_node(state: dict) -> dict:
    plan = state.get("option_plan")
    if not plan:
        return {"review_retry": False, "flagged_rows": []}

    rows = list(state.get("generated_rows") or [])
    report = option_plan.audit(rows, plan)
    flagged = sorted(set(report["violations"]) | set(_seed_misses(rows, plan)))
    round_no = state.get("review_round", 0)

    if flagged and round_no < max_rounds():
        logger.info("option_reviewer: %d row(s) of %s did not follow their assignment -- sending them back (round %d)",
                    len(flagged), state.get("screen"), round_no + 1)
        return {"flagged_rows": flagged, "review_retry": True}

    fixed = option_plan.enforce(rows, plan)
    if plan.get("seeds"):
        fixed += option_plan.fill_seed_fields(rows, state.get("generated_fields") or [], plan["seeds"])
    linked = option_plan.fill_self_parents(rows, plan.get("self_parents") or {}, seed=f"{state.get('module')}|{state.get('screen')}")

    # Last step, and only once: the model wrote the amounts in the profile's currency; size them for each row's currency.
    currency_notes: list[str] = []
    spec = plan.get("currency")
    if spec:
        converted, unknown, used = locale_rules.apply_currency(rows, spec)
        if converted:
            mix = ", ".join(f"{code} {n}" for code, n in sorted(used.items()))
            currency_notes.append(
                f"{converted} amount / rate value(s) were set for each row's own currency from {spec['base']} "
                f"(approximate demo rates). Rows per currency: {mix}."
            )
        if unknown:
            currency_notes.append(
                f"Amounts of rows with these currencies stay in {spec['base']}, because the currency was not recognised: "
                f"{', '.join(unknown[:6])}."
            )

    final = option_plan.audit(rows, plan)
    notes = option_plan.coverage_notes(plan, final, len(rows)) + currency_notes
    if len(rows) < plan["row_count"]:
        notes.append(f"Only {len(rows)} of the {plan['row_count']} planned rows were produced, so some options may be missing.")
    if fixed:
        notes.append(f"{fixed} value(s) the model still got wrong after being asked again were corrected to the planned option or master record.")
    if linked:
        notes.append(f"Hierarchy linked: {', '.join(sorted(plan['self_parents']))} point at earlier rows of this screen (first rows are roots).")
    logger.info("option_reviewer: %s done -- %d corrected, %d hierarchy cell(s), %d not covered",
                state.get("screen"), fixed, linked, len(final["missing"]))
    return {
        "generated_rows": rows,
        "review_retry": False,
        "flagged_rows": [],
        "option_notes": notes,
        "option_coverage": final["coverage"],
    }


async def regenerate_flagged_node(state: dict) -> dict:
    indexes = list(state.get("flagged_rows") or [])
    rows = list(state.get("generated_rows") or [])
    new_rows = await regenerate_rows(state, indexes) if indexes else []
    if len(new_rows) == len(indexes):
        for i, r in zip(indexes, new_rows):
            rows[i] = r
    return {"generated_rows": rows, "review_round": state.get("review_round", 0) + 1, "flagged_rows": []}