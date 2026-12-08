"""
Volume planner: how many rows each screen gets, and WHY.

One small, pure module (no LLM, no database) that every other part asks, so the plan preview, the log and the generator
always agree.

The user's row count is a MINIMUM by default:
  at_least  (default) rows = max(asked, rows needed to show every combination / every currency).
            "5 asked, 30 combinations" -> 30 rows. "100 asked, 30 combinations" -> 100 rows: all 30 combinations
            plus 70 varied extras.
  auto      (no number given) rows = max(AUTO floor, rows needed), at most the AUTO ceiling unless the combinations
            themselves need more. The reason says how the number was reached.
  exact     only when the user chooses it: exactly the asked number. If the combinations need more, the most
            representative ones are chosen (see option_plan.representative_rows) and the reason says so.

Environment (all optional):
  VOLUME_AUTO_FLOOR     smallest screen in auto mode                      default 10
  VOLUME_AUTO_MAX       largest screen in auto mode (combinations can go above it)   default 500
  VOLUME_HARD_MAX       absolute safety limit for any screen              default 10000
  PARENT_ROWS_CAP       most rows an automatically added parent screen gets   default 50
"""

import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

MODES = ("at_least", "auto", "exact")

# Screens that show more cases need a few more rows than the plain floor (auto mode only).
CASE_FLOORS = {"hierarchy_levels": 12, "name_styles": 12}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def auto_floor() -> int:
    return _env_int("VOLUME_AUTO_FLOOR", 10)


def auto_max() -> int:
    return max(auto_floor(), _env_int("VOLUME_AUTO_MAX", 500))


def hard_max() -> int:
    return _env_int("VOLUME_HARD_MAX", 10000)


def parent_rows_cap() -> int:
    return _env_int("PARENT_ROWS_CAP", 50)


def effective_mode(requested: int | None, mode: str | None) -> str:
    """No number means auto, whatever the mode says. An unknown mode means at_least."""
    if not requested:
        return "auto"
    return mode if mode in MODES else "at_least"


def parent_rows(requested: int | None) -> int:
    """Rows of a parent screen that was added automatically because a selected screen points at it."""
    return min(requested or auto_floor(), parent_rows_cap())


def _rows(n: int) -> str:
    return f"{n} row" + ("" if n == 1 else "s")


def decide(
    *,
    requested: int | None,
    mode: str | None = "at_least",
    combo_need: int = 0,
    combo_text: str = "",
    currency_need: int = 0,
    case_floor: int = 0,
    case_text: str = "",
    seed_count: int = 0,
    existing_total: int = 0,
    pairwise: bool = False,
) -> dict:
    """Returns {rows, requested, mode, need, reason, raised_from, limited_from}.

    combo_need    rows that show every combination of the screen's dropdowns (or every pair, above the safety limit)
    combo_text    e.g. "Status (3) x Type (4) = 12" for the reason sentence
    currency_need how many currencies a currency dropdown must show
    case_floor    extra floor from the screen's features (hierarchy, name styles); used in auto mode only
    seed_count    a fixed master set (the currency screen): exactly that many rows
    existing_total rows already stored when adding to them: the asked number is added, never raised
    pairwise      combo_need counts the rows that show every PAIR of options (too many dropdowns to cross them all)
    """
    requested = requested if requested and requested > 0 else None
    m = effective_mode(requested, mode)
    need = max(combo_need, currency_need)
    out = {"rows": 0, "requested": requested, "mode": m, "need": need, "reason": "", "raised_from": None, "limited_from": None}

    if seed_count:
        out.update(rows=seed_count, mode="seed", reason=f"Fixed master set: {_rows(seed_count)}, one per currency.")
        return out

    if existing_total:
        n = min(requested or auto_floor(), hard_max())
        out.update(rows=n, mode="continue", reason=f"Adding {_rows(n)} to the {existing_total} already stored. Combinations are not forced when adding.")
        return out

    if m == "auto":
        rows = max(auto_floor(), need, case_floor)
        rows = max(min(rows, auto_max()), need)           # the ceiling never cuts the combinations
        if need and need >= max(auto_floor(), case_floor):
            reason = (f"Auto: {combo_text} rows, so every combination appears." if combo_text and not pairwise and "=" in combo_text
                      else f"Auto: {combo_text or f'{need} currencies'}: {_rows(need)}, so every option appears.")
        elif need:
            reason = f"Auto: the combinations need {_rows(need)}; the smallest demo set is {auto_floor()}, so {_rows(rows)}."
        elif case_floor > auto_floor():
            reason = f"Auto: {case_text or 'this screen shows several cases'}, so {_rows(rows)}."
        else:
            reason = f"Auto: no dropdown combinations on this screen, so the standard demo set of {_rows(rows)}."
    elif m == "exact":
        rows = requested
        if need > requested:
            out["limited_from"] = need
            what = f"the {need} rows that show every pair of options" if pairwise else f"{need} combinations"
            reason = f"Exactly {_rows(requested)} as asked. They cover the most representative {requested} of {what}."
        else:
            reason = f"Exactly {_rows(requested)} as asked."
            if need and requested > need:
                reason += f" All {need} combinations appear, the rest repeat them with different values."
    else:  # at_least
        rows = max(requested, need)
        if need > requested:
            out["raised_from"] = requested
            reason = f"You asked for {requested}; generating {rows} so every combination appears ({combo_text or f'{need} currencies'})."
        elif need and requested > need:
            reason = f"{_rows(requested)} as asked: all {need} combinations plus {requested - need} varied extra rows."
        else:
            reason = f"{_rows(requested)} as asked."

    if rows > hard_max():
        reason += f" Limited to {hard_max()} rows (VOLUME_HARD_MAX)."
        rows = hard_max()
    out.update(rows=rows, reason=reason)
    return out


# ---------------------------------------------------------------------------------------------------------------------
# From the Stage 1 feature catalog (screen_features.py): used by the plan preview, before any field is fetched
# ---------------------------------------------------------------------------------------------------------------------

_N_OPTIONS = re.compile(r"(\d+)\s+options?")


def estimate_from_features(features: list[dict]) -> dict:
    """{combo_need, combo_text, currency_need, case_floor, case_text} read from a screen's feature list.
    An estimate: the generator counts again with the real fields (and without dropdowns that point at other screens)."""
    from service import locale_rules, option_plan  # lazy: option_plan imports this module

    combo_need, combo_text, currency_need = 0, "", 0
    case_floor, case_text = 0, ""
    for f in features or []:
        kind = f.get("kind")
        if kind == "option_combination":
            counts = [int(m.group(1)) for v in f.get("variants") or [] if (m := _N_OPTIONS.search(str(v)))]
            product = f.get("combinations") or 0
            limit = option_plan.max_combination_rows()
            names = [str(v).split(":")[0] for v in f.get("variants") or []]
            if product and product <= limit:
                combo_need = product
                combo_text = " x ".join(f"{n} ({c})" for n, c in zip(names, counts))[:120] + f" = {product}" if counts else f"{product} combinations"
            elif product:
                top = sorted(counts, reverse=True)
                combo_need = (top[0] * top[1]) if len(top) >= 2 else limit
                combo_text = f"every pair of options of {len(counts)} dropdowns"
        elif kind in ("currency_variants", "language_variants"):
            total = int(f.get("optionsTotal") or 0)
            if total <= locale_rules.all_options_max():
                currency_need = max(currency_need, total)
        if kind in CASE_FLOORS and CASE_FLOORS[kind] > case_floor:
            case_floor = CASE_FLOORS[kind]
            case_text = (f.get("title") or kind).strip()
    return {"combo_need": combo_need, "combo_text": combo_text, "currency_need": currency_need, "case_floor": case_floor, "case_text": case_text}


async def screen_hint(screen_id: str | None) -> dict:
    """Features-based numbers for one screen. Never raises: on any problem the numbers are 0 (the plan then rests on the
    dropdowns alone)."""
    empty = {"combo_need": 0, "combo_text": "", "currency_need": 0, "case_floor": 0, "case_text": ""}
    if not screen_id:
        return empty
    try:
        from service import screen_features
        data = await screen_features.get_screen_features(screen_id)
        return estimate_from_features((data or {}).get("features") or []) if data else empty
    except Exception as e:  # noqa: BLE001
        logger.warning("volume_planner: features of %s not available (%s); planning from the dropdowns only", screen_id, e)
        return empty


async def preview(screen_id: str, *, requested: int | None, mode: str | None, existing_total: int = 0,
                  size_floor: int = 0, size_text: str = "") -> dict:
    """What the plan preview shows for one screen: decide() on the feature estimate, marked as an estimate."""
    h = await screen_hint(screen_id)
    eff = effective_mode(requested, mode)
    floor, text = h["case_floor"], h["case_text"]
    if size_floor > floor:                       # company size (service/locale_rules.py)
        floor, text = size_floor, size_text
    plan = decide(
        requested=requested, mode=mode, combo_need=h["combo_need"], combo_text=h["combo_text"], currency_need=h["currency_need"],
        case_floor=floor if eff == "auto" else 0, case_text=text, existing_total=existing_total,
    )
    plan["estimated"] = True
    return plan