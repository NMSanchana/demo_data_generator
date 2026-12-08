"""
Closed-option planning for one screen: the small mechanical part that sits underneath the Option Planner and Option
Reviewer agents (Agents/option_planner_agent.py, Agents/option_reviewer_agent.py).

The agents decide WHAT is sensible (which combinations are impossible, which rows to send back). This module does only the
counting that a language model gets wrong at 100+ rows:

  clean_options        PIE allowedValues -> real options only (no "Please Select", no duplicates, no translation keys)
  closed_fields        which fields of a screen have a real option list
  plan_assignments     which option / parent value every row must carry, so that every option, every combination
                       (or, above the safety limit, every pair of options) and every parent value is used
  audit / enforce      check the finished rows against that plan, and put right a cell the model still got wrong
  fill_self_parents    hierarchy fields that point at the same screen (Account Schedule -> Parent)
  plan_volume          how many rows the screen gets and why (the decision itself is service/volume_planner.py)
  representative_rows  when fewer rows than combinations are wanted (volume_mode "exact"): the most representative ones

Currency / language / country dropdowns are special (service/locale_rules.py): ALL of their own options are used, however
long the list (up to LOCALE_ALL_OPTIONS_MAX), and when fewer rows than options are wanted the profile's own comes first.

Nothing here calls the LLM, PIE, APM or the database.
"""

import hashlib
import itertools
import logging
import os
import random
import re
from typing import Any

from service import locale_rules, volume_planner

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def max_combination_rows() -> int:
    """Largest number of rows used to cover every full combination. Above it, every PAIR of options is covered instead."""
    return _env_int("OPTION_MAX_COMBINATION_ROWS", 500)


def large_list_size() -> int:
    """A list with more options than this (years, 0-100 counts) is not crossed with the others and need not be fully used."""
    return _env_int("OPTION_LARGE_LIST", 30)


def currency_table() -> str:
    return (os.getenv("CURRENCY_TABLE") or "MCURRENCY").strip().upper()


# ----------------------------------------------------------------------
# Cleaning PIE option lists
# ----------------------------------------------------------------------

_PLACEHOLDER_KEYS = {
    "select", "pleaseselect", "selectone", "selectvalue", "selectoption", "selectanoption", "choose", "chooseone",
    "pleasechoose", "selectfromlist", "selectany",
}
_TRANSLATION_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")


def _key(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


# "Select Type", "Choose one", "Please select an option", "-- Select --": a prompt of the dropdown, never a real option.
_PLACEHOLDER_LABEL = re.compile(
    r"^\W*(please\s+)?(select|choose|pick)(\s+(an?|the))?(\s+(one|option|value|type|item|from list))?\W*$", re.I
)


def is_placeholder(label: Any) -> bool:
    k = _key(label)
    return k == "" or k in _PLACEHOLDER_KEYS or _PLACEHOLDER_LABEL.match(str(label).strip()) is not None


def _empty_value(v: Any) -> bool:
    """The code of a dropdown prompt: PIE keeps {"value": "", "label": "Select Type"} as the first entry."""
    return v is None or (isinstance(v, str) and v.strip() == "")


def humanize(label: str) -> str:
    """'Insurance.Combo.Pending' (a translation key) -> 'Pending'; 'manpowerrequest.Status.Draft' -> 'Draft'."""
    text = str(label).strip()
    if _TRANSLATION_KEY.match(text):
        last = text.split(".")[-1].replace("_", " ")
        text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", last).strip()
        text = text[:1].upper() + text[1:]
    return text


def clean_options(raw: Any) -> list[dict]:
    """PIE allowedValues ([{value, label}] or plain values) -> [{value, label}] holding only the real options.

    Removed: placeholders ("Please Select", "--select--", empty), repeated labels (the year lists repeat years) and
    options without any text. Translation keys become readable text. The ORDER and the original codes are kept."""
    out: list[dict] = []
    seen: set[str] = set()
    for it in raw if isinstance(raw, list) else []:
        if isinstance(it, dict):
            value, label = it.get("value"), it.get("label")
            if "value" in it and _empty_value(value):
                continue  # an option without a code is the dropdown's prompt (Select Type), not a value
        else:
            value, label = it, it
        if isinstance(value, bool) or isinstance(label, bool):
            continue
        if label is None or str(label).strip() == "":
            label = value
        if label is None or isinstance(label, (dict, list)):
            continue
        label = humanize(str(label))
        if is_placeholder(label):
            continue
        k = label.casefold()
        if k in seen:
            continue
        seen.add(k)
        out.append({"value": value if value is not None else label, "label": label})
    return out


# ----------------------------------------------------------------------
# Which fields are closed lists
# ----------------------------------------------------------------------

def closed_fields(fields: list[dict]) -> list[dict]:
    """[{name, label, options: [labels], codes: {label: code}, tag}] for every field that has a real option list.
    tag is "currency" | "language" | "country" | None."""
    out: list[dict] = []
    for f in fields:
        raw = f.get("options") or f.get("allowed_values")
        opts = clean_options(raw)
        if not opts:
            continue
        tag = locale_rules.field_tag(f, [o["label"] for o in opts])
        if f.get("kind") == "identifier" and not tag:
            continue
        out.append({
            "tag": tag,
            "name": f["field_name"],
            "label": f.get("label") or f["field_name"],
            "options": [o["label"] for o in opts],
            "codes": {o["label"]: o["value"] for o in opts},
        })
    return out


def norm_value(v: Any) -> str:
    """Comparison form of a cell: trimmed, case-insensitive, True/'true' alike, 5.0 == 5."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip().casefold() if v is not None else ""


def _rng(seed: str) -> random.Random:
    return random.Random(int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12], 16))


# ----------------------------------------------------------------------
# Combinations
# ----------------------------------------------------------------------

def _excluded(row: dict, exclude: list[dict]) -> bool:
    for e in exclude:
        if e and all(norm_value(row.get(k)) == norm_value(v) for k, v in e.items()):
            return True
    return False


def _covers_every_option(rows: list[dict], combo_fields: list[dict]) -> bool:
    for cf in combo_fields:
        used = {norm_value(r.get(cf["name"])) for r in rows}
        if any(norm_value(o) not in used for o in cf["options"]):
            return False
    return True


def _pairwise(combo_fields: list[dict], exclude: list[dict], rng: random.Random, limit: int) -> tuple[list[dict], int, int]:
    """Greedy covering array: rows such that every pair of options of two different fields appears at least once.
    Stops at `limit` rows; every single option is still used at least once. Returns (rows, pairs missed, pairs in all)."""
    names = [cf["name"] for cf in combo_fields]
    opts = {cf["name"]: list(cf["options"]) for cf in combo_fields}
    uncovered: dict[tuple, None] = {}
    for a, b in itertools.combinations(names, 2):
        for oa in opts[a]:
            for ob in opts[b]:
                uncovered[((a, oa), (b, ob))] = None
    pairs_total = len(uncovered)
    rows: list[dict] = []
    while uncovered and len(rows) < limit:
        (fa, va), (fb, vb) = next(iter(uncovered))
        row = {fa: va, fb: vb}
        rest = [n for n in names if n not in row]
        rng.shuffle(rest)
        for n in rest:
            best, best_gain = opts[n][0], -1
            for o in opts[n]:
                gain = 0
                for m, mv in row.items():
                    pair = ((m, mv), (n, o)) if names.index(m) < names.index(n) else ((n, o), (m, mv))
                    if pair in uncovered:
                        gain += 1
                if gain > best_gain:
                    best, best_gain = o, gain
            row[n] = best
        if _excluded(row, exclude):
            del uncovered[((fa, va), (fb, vb))]
            continue
        for a, b in itertools.combinations(names, 2):
            uncovered.pop(((a, row[a]), (b, row[b])), None)
        rows.append({n: row[n] for n in names})

    # truncated at the limit: make sure every option still appears at least once
    for n in names:
        used = {norm_value(r[n]) for r in rows}
        for o in opts[n]:
            if norm_value(o) not in used:
                extra = {m: rng.choice(opts[m]) for m in names}
                extra[n] = o
                rows.append(extra)
                used.add(norm_value(o))
    return rows, len(uncovered), pairs_total


def build_combinations(combo_fields: list[dict], exclude: list[dict], seed: str) -> tuple[list[dict], str, int, int, dict]:
    """(rows, mode, total_possible, excluded_count, info). mode: 'full' (every combination), 'pairwise' (every pair of
    options, as far as the row limit allows) or 'none'. info = {"pairs_total", "pairs_missed"} in pairwise mode.

    An exclusion (a combination the Option Planner judged impossible) is only honoured when every option still
    appears in at least one remaining row; otherwise it is ignored."""
    if not combo_fields:
        return [{}], "none", 1, 0, {}
    rng = _rng(seed + "|combos")
    total = 1
    for cf in combo_fields:
        total *= len(cf["options"])
    limit = max_combination_rows()
    exclude = [e for e in (exclude or []) if isinstance(e, dict) and e]

    if total <= limit:
        names = [cf["name"] for cf in combo_fields]
        rows = [dict(zip(names, vals)) for vals in itertools.product(*[cf["options"] for cf in combo_fields])]
        kept = rows
        honoured: list[dict] = []
        for e in exclude:
            trial = [r for r in kept if not _excluded(r, [e])]
            if len(trial) < len(kept) and trial and _covers_every_option(trial, combo_fields):
                kept = trial
                honoured.append(e)
        rng.shuffle(kept)
        return kept, "full", total, len(rows) - len(kept), {}

    rows, missed, pairs_total = _pairwise(combo_fields, exclude, rng, limit=limit)
    rng.shuffle(rows)
    return rows, "pairwise", total, 0, {"pairs_total": pairs_total, "pairs_missed": missed}


def representative_rows(combos: list[dict], combo_fields: list[dict], n: int, seed: str) -> list[dict]:
    """The `n` rows of `combos` that show the most: first every option of every dropdown, then as many option PAIRS as
    n rows allow. Not the first n rows: those would all share the first option of the first dropdown."""
    if n >= len(combos) or not combo_fields:
        return list(combos)
    names = [cf["name"] for cf in combo_fields]
    pool = list(combos)
    rng = _rng(seed + "|representative")
    rng.shuffle(pool)                                   # ties are broken by a seeded shuffle, never by position
    if len(pool) > 3000:
        pool = pool[:3000]

    def singles(r: dict) -> set:
        return {(k, norm_value(r.get(k))) for k in names}

    def pairs(r: dict) -> set:
        return {((a, norm_value(r.get(a))), (b, norm_value(r.get(b)))) for a, b in itertools.combinations(names, 2)}

    info = [(r, singles(r), pairs(r)) for r in pool]
    seen_s: set = set()
    seen_p: set = set()
    chosen: list[dict] = []
    while len(chosen) < n and info:
        best_i, best_score = 0, -1
        for i, (_, s_, p_) in enumerate(info):
            score = 1000 * len(s_ - seen_s) + len(p_ - seen_p)
            if score > best_score:
                best_i, best_score = i, score
        r, s_, p_ = info.pop(best_i)
        chosen.append(r)
        seen_s |= s_
        seen_p |= p_
    return chosen


def _combo_text(combo_fields: list[dict], rows: int, mode: str, possible: int) -> str:
    """'Status (3) x Type (4) = 12' for the reason sentence."""
    if not combo_fields:
        return ""
    if mode == "pairwise":
        return f"every pair of options of {len(combo_fields)} dropdowns ({possible:.3g} possible combinations)"
    parts = " x ".join(f"{_label(c)} ({len(c['options'])})" for c in combo_fields[:6])
    if len(combo_fields) > 6:
        parts += f" x {len(combo_fields) - 6} more"
    return f"{parts} = {rows}"


# ----------------------------------------------------------------------
# The plan
# ----------------------------------------------------------------------

def _label(f: dict) -> str:
    return str(f.get("label") or f.get("field_name") or f.get("name"))


def analyse(fields: list[dict], parent_values: dict[str, list] | None) -> dict:
    """What the Option Planner agent is shown: the closed lists, the checkboxes and the linked fields of this screen."""
    parent_values = parent_values or {}
    cl = closed_fields(fields)
    large = large_list_size()
    closed_names = {c["name"] for c in cl}
    link_tables = {f["field_name"]: str(f.get("fk_table") or "").upper() for f in fields}
    link_tags = {f["field_name"]: locale_rules.field_tag(f) for f in fields if f.get("fk_table")}
    locale_max = locale_rules.all_options_max()
    every = {c["name"] for c in cl if c["tag"] and large < len(c["options"]) <= locale_max}
    return {
        "combination": [c for c in cl if 2 <= len(c["options"]) <= large and c["name"] not in parent_values],
        "single": [c for c in cl if len(c["options"]) == 1 and c["name"] not in parent_values],
        "locale": [c for c in cl if c["name"] in every and c["name"] not in parent_values],
        "long": [c for c in cl if len(c["options"]) > large and c["name"] not in every and c["name"] not in parent_values],
        "checkbox": [f["field_name"] for f in fields if f.get("kind") == "checkbox" and f["field_name"] not in closed_names
                     and f["field_name"] not in parent_values],
        "linked": {n: {"values": list(v), "table": link_tables.get(n, ""), "tag": link_tags.get(n)}
                   for n, v in parent_values.items() if v},
    }


def _every_linked(info: dict) -> bool:
    """A link to the currency / language / country master uses every parent value, not only as many as there are rows."""
    return info["table"] == currency_table() or (bool(info.get("tag")) and len(info["values"]) <= locale_rules.all_options_max())


def _locale_need(a: dict, labels: dict[str, str]) -> tuple[int, str]:
    """(rows needed so every currency / language / country appears, the words for the reason sentence)."""
    need, text = 0, ""
    items = [(c["name"], len(c["options"])) for c in a["locale"]]
    items += [(n, len(i["values"])) for n, i in a["linked"].items() if _every_linked(i)]
    for name, n in items:
        if n > need:
            need, text = n, f"all {n} options of {labels.get(name, name)}"
    return need, text


def plan_volume(fields: list[dict], parent_values: dict[str, list] | None, requested: int | None, exclude: list[dict] | None = None,
                seed_count: int = 0, existing_total: int = 0, volume_mode: str = "at_least", case_floor: int = 0,
                case_text: str = "") -> dict:
    """How many rows the screen will have and why: volume_planner.decide() fed with this screen's real dropdowns.
    The same numbers plan_assignments() uses, so the log, the job and the generator agree."""
    a = analyse(fields, parent_values)
    combos, mode, possible, _, _ = build_combinations(a["combination"], exclude or [], "count")
    need = len(combos) if a["combination"] else 0
    loc_need, loc_text = _locale_need(a, {f["field_name"]: _label(f) for f in fields})
    text = loc_text if loc_need > need else _combo_text(a["combination"], need, mode, possible)
    return volume_planner.decide(
        requested=requested, mode=volume_mode, combo_need=need, combo_text=text,
        currency_need=loc_need, case_floor=case_floor, case_text=case_text, seed_count=seed_count, existing_total=existing_total,
        pairwise=(mode == "pairwise"),
    )


def planned_row_count(fields: list[dict], parent_values: dict[str, list] | None, requested: int | None, exclude: list[dict] | None = None,
                      seed_count: int = 0, existing_total: int = 0, volume_mode: str = "at_least", case_floor: int = 0) -> int:
    """How many rows the screen will have (see plan_volume for the reason)."""
    return plan_volume(fields, parent_values, requested, exclude, seed_count, existing_total, volume_mode, case_floor)["rows"]


def plan_assignments(
    fields: list[dict],
    parent_values: dict[str, list] | None,
    *,
    requested: int | None,
    exclude: list[dict] | None = None,
    seed: str = "",
    existing_total: int = 0,
    seed_rows: list[dict] | None = None,
    volume_mode: str = "at_least",
    case_floor: int = 0,
    case_text: str = "",
    preferred: dict | None = None,
) -> dict:
    """Decide, for every row, which option / parent value each closed or linked field must carry.

    Returns {
      "row_count":    final number of rows (see service/volume_planner.py: a number asked for is a minimum unless volume_mode is "exact"),
      "volume":       the volume decision: {rows, requested, mode, need, reason, raised_from, limited_from},
      "assignments":  [{field name: value}] one per row,
      "required":     {field name: {"kind", "label", "values": [norm values that must appear], "total": int}},
      "closed":       {field name: {"label", "options", "codes"}},
      "mode":         "full" | "pairwise" | "none" | "continue" | "seed",
      "combination_fields": [names], "combos": int, "possible": int, "excluded": int, "raised_from": int | None,
    }
    """
    parent_values = parent_values or {}
    a = analyse(fields, parent_values)
    labels = {f["field_name"]: _label(f) for f in fields}
    rng = _rng(seed + "|assign")
    preferred = preferred or {}

    def own_first(values: list, tag: str | None) -> list:
        """The profile's own currency / language / country first, so it appears even when there are few rows."""
        return sorted(values, key=lambda v: not locale_rules.matches(tag, v, preferred.get(tag or "")))

    combos, mode, possible, excluded, pair_info = build_combinations(a["combination"], exclude or [], seed)
    n_all = len(combos)

    combo_need = n_all if a["combination"] else 0
    loc_need, loc_text = _locale_need(a, labels)
    vol = volume_planner.decide(
        requested=requested, mode=volume_mode,
        combo_need=combo_need, combo_text=loc_text if loc_need > combo_need else _combo_text(a["combination"], n_all, mode, possible),
        currency_need=loc_need, case_floor=case_floor, case_text=case_text,
        seed_count=len(seed_rows or []), existing_total=existing_total, pairwise=(mode == "pairwise"),
    )
    rows_n = vol["rows"]
    start = existing_total if vol["mode"] == "continue" else 0
    if seed_rows:
        mode = "seed"
    elif vol["mode"] == "continue":
        mode = "continue"
    elif vol["limited_from"] and rows_n < n_all:
        combos = representative_rows(combos, a["combination"], rows_n, seed)
        for cf in a["combination"]:
            own = next((o for o in cf["options"] if locale_rules.matches(cf["tag"], o, preferred.get(cf["tag"] or ""))), None)
            if own is not None and combos and not any(c.get(cf["name"]) == own for c in combos):
                combos[0] = {**combos[0], cf["name"]: own}
    n_combo = len(combos)

    assignments: list[dict] = [{} for _ in range(rows_n)]
    required: dict[str, dict] = {}

    for i in range(rows_n):
        combo = combos[(start + i) % n_combo] if n_combo else {}
        assignments[i].update(combo)
    for cf in a["combination"]:
        values = [norm_value(o) for o in cf["options"]]
        if vol["limited_from"]:                         # fewer rows than combinations: only the options that fit must appear
            used_opts = {norm_value(c.get(cf["name"])) for c in combos}
            values = [v for v in values if v in used_opts]
        required[cf["name"]] = {"kind": "combination", "label": labels[cf["name"]], "values": values,
                                "shown": [o for o in cf["options"] if norm_value(o) in set(values)], "total": len(cf["options"])}

    for cf in a["single"]:
        for i in range(rows_n):
            assignments[i][cf["name"]] = cf["options"][0]
        required[cf["name"]] = {"kind": "single", "label": labels[cf["name"]], "values": [norm_value(cf["options"][0])],
                                "shown": list(cf["options"]), "total": 1}

    for cf in a["locale"]:
        order = list(cf["options"])
        _rng(seed + "|locale|" + cf["name"]).shuffle(order)
        order = own_first(order, cf["tag"])
        for i in range(rows_n):
            assignments[i][cf["name"]] = order[(start + i) % len(order)]
        shown = order[:min(len(order), rows_n)]
        required[cf["name"]] = {"kind": "locale", "label": labels[cf["name"]], "values": [norm_value(v) for v in shown],
                                "shown": shown, "total": len(order)}

    for cf in a["long"]:
        order = list(cf["options"])
        _rng(seed + "|long|" + cf["name"]).shuffle(order)
        for i in range(rows_n):
            assignments[i][cf["name"]] = order[(start + i) % len(order)]
        required[cf["name"]] = {"kind": "long", "label": labels[cf["name"]], "values": [], "shown": list(order), "total": len(order)}

    for name in a["checkbox"]:
        off = rng.randrange(2)
        for i in range(rows_n):
            assignments[i][name] = bool((start + i + off) % 2)
        required[name] = {"kind": "checkbox", "label": labels[name], "values": ["true", "false"] if rows_n >= 2 else [],
                          "shown": ["true", "false"], "total": 2}

    for name, info in a["linked"].items():
        vals = list(info["values"])
        _rng(seed + "|link|" + name).shuffle(vals)
        vals = own_first(vals, info.get("tag"))
        for i in range(rows_n):
            assignments[i][name] = vals[(start + i) % len(vals)]
        every = _every_linked(info)
        need_n = min(len(vals), rows_n)
        required[name] = {"kind": "currency" if every else "linked", "label": labels[name],
                          "values": [norm_value(v) for v in vals[:need_n]] if every else [],
                          "shown": vals[:need_n] if every else vals, "total": len(vals), "need": need_n}

    return {
        "row_count": rows_n,
        "assignments": assignments,
        "required": required,
        "closed": {c["name"]: c for c in closed_fields(fields)},
        "mode": mode,
        "combination_fields": [c["name"] for c in a["combination"]],
        "combos": n_all,
        "combos_used": n_combo,
        "possible": possible,
        "excluded": excluded,
        "pairs": pair_info,
        "raised_from": vol["raised_from"],
        "requested": requested,
        "volume": vol,
    }


# ----------------------------------------------------------------------
# Audit / enforce
# ----------------------------------------------------------------------

def audit(rows: list[dict], plan: dict) -> dict:
    """{violations: {row index: [fields]}, coverage: [{field, label, kind, used, total, ok}], missing: [text]}."""
    assignments = plan.get("assignments") or []
    violations: dict[int, list[str]] = {}
    for i, row in enumerate(rows):
        if i >= len(assignments):
            break
        for name, want in assignments[i].items():
            if norm_value(row.get(name)) != norm_value(want):
                violations.setdefault(i, []).append(name)

    coverage: list[dict] = []
    missing: list[str] = []
    for name, req in (plan.get("required") or {}).items():
        used = {norm_value(r.get(name)) for r in rows if r.get(name) not in (None, "")}
        if req["kind"] in ("combination", "single", "currency", "locale", "checkbox"):
            wanted = req["values"]
            hit = sum(1 for v in wanted if v in used)
            total = req["total"] if req["kind"] in ("combination", "currency", "locale") else (len(wanted) or req["total"])
            ok = hit == len(wanted)
            if not ok:
                lost = [s for s, v in zip(req["shown"], wanted) if v not in used]
                missing.append(f"{req['label']}: not used - {', '.join(map(str, lost[:6]))}{'...' if len(lost) > 6 else ''}")
        elif req["kind"] == "linked":
            hit, total = len(used), req["total"]
            ok = hit >= req.get("need", 0)
            if not ok:
                missing.append(f"{req['label']}: only {hit} of {total} parent values used")
        else:
            hit, total, ok = len(used), req["total"], True
        coverage.append({"field": name, "label": req["label"], "kind": req["kind"], "used": hit, "total": total, "ok": ok})
    return {"violations": violations, "coverage": coverage, "missing": missing}


def enforce(rows: list[dict], plan: dict) -> int:
    """Last resort after the model was asked twice: write the assigned value into every cell that still differs."""
    fixed = 0
    assignments = plan.get("assignments") or []
    for i, row in enumerate(rows):
        if i >= len(assignments):
            break
        for name, want in assignments[i].items():
            if norm_value(row.get(name)) != norm_value(want):
                row[name] = want
                fixed += 1
    return fixed


def coverage_notes(plan: dict, report: dict, rows_n: int) -> list[str]:
    """The lines shown under the screen: row growth, mode, per-field coverage and anything not covered."""
    notes: list[str] = []
    vol = plan.get("volume") or {}
    if vol.get("reason") and plan.get("mode") != "continue":
        notes.append(vol["reason"])
    elif plan.get("mode") == "seed":
        notes.append(f"Fixed master set: exactly {rows_n} rows, one per currency of the demo set.")
    elif plan.get("raised_from"):
        names = [plan["required"][n]["label"] for n in plan.get("combination_fields", []) if n in plan["required"]]
        why = " x ".join(f"{plan['required'][n]['label']} ({plan['required'][n]['total']})" for n in plan.get("combination_fields", [])[:6])
        if any(c["kind"] == "currency" for c in report["coverage"]) and not names:
            why = "every currency"
        what = "every option and as many option pairs as the limit allows appear" if plan.get("mode") == "pairwise" else "every option combination appears"
        notes.append(f"Rows raised from {plan['raised_from']} to {rows_n} so {what}" + (f": {why}." if why and plan.get("mode") != "pairwise" else "."))
    mode = plan.get("mode")
    if vol.get("limited_from") and plan.get("combination_fields"):
        pass  # the volume reason above already says how much of the combinations these rows cover
    elif mode == "full" and plan.get("combination_fields"):
        extra = f" ({plan['excluded']} impossible combination(s) left out)" if plan.get("excluded") else ""
        notes.append(f"All {plan['combos']} combinations of the option fields are present{extra}.")
    elif mode == "pairwise":
        pi = plan.get("pairs") or {}
        done = pi.get("pairs_total", 0) - pi.get("pairs_missed", 0)
        if pi.get("pairs_missed"):
            notes.append(
                f"The option fields have far more than {max_combination_rows()} combinations. Every option appears, and {done} of "
                f"{pi['pairs_total']} option pairs ({plan['combos']} rows, the limit)."
            )
        else:
            notes.append(
                f"The option fields have {plan['possible']:.3g} possible combinations, more than the limit of {max_combination_rows()}. "
                f"Every option and every pair of options appears instead ({plan['combos']} rows)."
            )
    elif mode == "continue":
        notes.append("Adding to existing rows: options continue from where the earlier rows stopped; full coverage is not forced.")
    parts = []
    for c in report["coverage"]:
        if c["kind"] == "long":
            parts.append(f"{c['label']} {c['used']}/{c['total']} (long list)")
        elif c["kind"] == "linked":
            parts.append(f"{c['label']} {c['used']}/{c['total']} parent values")
        elif c["kind"] == "single":
            continue
        else:
            parts.append(f"{c['label']} {c['used']}/{c['total']}")
    if parts:
        notes.append("Coverage: " + ", ".join(parts[:14]) + (f" and {len(parts) - 14} more." if len(parts) > 14 else "."))
    if mode != "continue":
        for m in report["missing"]:
            notes.append(f"Not covered - {m}")
    return notes


# ----------------------------------------------------------------------
# Hierarchies that point at their own screen
# ----------------------------------------------------------------------

def fill_self_parents(rows: list[dict], specs: dict[str, str], seed: str = "") -> int:
    """specs {field: via field}. The first rows are roots (empty); every later row takes the `via` value of an EARLIER row.
    Returns how many cells were set."""
    set_n = 0
    for field, via in specs.items():
        if not rows:
            continue
        rng = _rng(seed + "|self|" + field)
        roots = max(1, round(len(rows) * 0.3))
        for i, row in enumerate(rows):
            if i < roots:
                row[field] = ""
                continue
            pool = [r.get(via) for r in rows[:i] if r.get(via) not in (None, "") and norm_value(r.get(via)) != norm_value(row.get(via))]
            if pool:
                row[field] = rng.choice(pool)
                set_n += 1
    return set_n


# ----------------------------------------------------------------------
# Currency master set
# ----------------------------------------------------------------------

DEFAULT_CURRENCIES = [
    {"code": "INR", "name": "Indian Rupee", "symbol": "₹"},
    {"code": "USD", "name": "US Dollar", "symbol": "$"},
    {"code": "EUR", "name": "Euro", "symbol": "€"},
    {"code": "GBP", "name": "Pound Sterling", "symbol": "£"},
    {"code": "AED", "name": "UAE Dirham", "symbol": "AED"},
    {"code": "SGD", "name": "Singapore Dollar", "symbol": "S$"},
    {"code": "JPY", "name": "Japanese Yen", "symbol": "¥"},
    {"code": "AUD", "name": "Australian Dollar", "symbol": "A$"},
]


def _currency_record(code: str) -> dict:
    name, symbol = locale_rules.CURRENCIES.get(code, (code, code))[:2]
    return {"code": code, "name": name, "symbol": symbol}


def currency_set(own: str | None = None) -> list[dict]:
    """The records of the currency master. CURRENCY_SET in .env may list codes ("INR,USD,EUR"). The profile's own
    currency (`own`) is always part of the set and comes first."""
    raw = (os.getenv("CURRENCY_SET") or "").strip()
    codes = [c.strip().upper() for c in raw.split(",") if c.strip()] or [c["code"] for c in DEFAULT_CURRENCIES]
    if own:
        codes = [own] + [c for c in codes if c != own]
    return [_currency_record(c) for c in codes]


def fill_seed_fields(rows: list[dict], fields: list[dict], seed_rows: list[dict]) -> int:
    """Write the fixed currency code / name / symbol into the matching fields of each row of the currency master."""
    def pick(*needles: str, avoid: tuple[str, ...] = ()) -> str | None:
        for f in fields:
            k = _key(f["field_name"]) + " " + _key(f.get("label") or "")
            if any(n in k for n in needles) and not any(a in k for a in avoid):
                return f["field_name"]
        return None

    code_f = pick("currencycode", "code", avoid=("id", "decimal", "short"))
    name_f = pick("currencyname", "name", avoid=("id", "short", "decimal", "sub", "fraction"))
    sym_f = pick("symbol")
    n = 0
    for row, s in zip(rows, seed_rows):
        for f, key in ((code_f, "code"), (name_f, "name"), (sym_f, "symbol")):
            if f and norm_value(row.get(f)) != norm_value(s[key]):
                row[f] = s[key]
                n += 1
    return n

# ----------------------------------------------------------------------
# What is shown must be a real option
# ----------------------------------------------------------------------

def snap_to_options(rows: list[dict], fields: list[dict], skip: set[str] | None = None) -> list[str]:
    """Makes every cell of a closed-list field (DomainType: Production / Quality / Maintenance / General) hold the LABEL of
    one real option, because the label is what the screen shows and what is pushed (the code is found from it at push time).

      - a cell holding the option's code (3) becomes its label (General);
      - a cell holding a placeholder ('Select Type'), an empty value or anything outside the list gets the next real option,
        in rotation, so all options stay in use.
    Returns one plain sentence per field that needed a correction. Nothing here calls the LLM."""
    notes: list[str] = []
    skip = skip or set()
    for cf in closed_fields(fields):
        name = cf["name"]
        if name in skip:
            continue
        labels = cf["options"]
        by_label = {norm_value(lb): lb for lb in labels}
        by_code = {norm_value(code): lb for lb, code in cf["codes"].items()}
        turned, replaced = 0, 0
        for i, row in enumerate(rows):
            if name not in row:
                continue
            cur = norm_value(row.get(name))
            if cur in by_label:
                if row[name] != by_label[cur]:
                    row[name] = by_label[cur]  # same option, written exactly as the list has it
                continue
            if cur in by_code:
                row[name] = by_code[cur]
                turned += 1
                continue
            row[name] = labels[(replaced + i) % len(labels)]
            replaced += 1
        if turned:
            notes.append(f"{cf['label']}: {turned} code(s) written as the option name they stand for.")
        if replaced:
            notes.append(f"{cf['label']}: {replaced} value(s) that are not a real option (placeholder, empty or unknown) were replaced with real options: {', '.join(labels[:6])}.")
    return notes