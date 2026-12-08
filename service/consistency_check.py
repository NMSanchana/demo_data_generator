"""
Cross-screen consistency check: "one name = one entity everywhere".

A Checker lives for one Generate run. Every screen is checked right after it is generated (so the page shows the
corrected rows), against what the run already knows:

  1. ENTITIES. A row whose entity fields do not match a record of the connected universe (service/entity_registry.py)
     is corrected to that record: the code of EMP-0007 always goes with her name, her department and her email. A row
     whose entity is not in the universe at all (an orphan) is given a real record instead.
  2. SAME CODE, DIFFERENT NAME. For every code + name pair of fields (AccountCode / AccountName, ItemCode / ItemName) the
     first screen that carries a code decides its name; a later screen that shows the same code with another name is
     corrected. The universe's records, the screens generated earlier in the run and the parent screens already stored in
     the profile all count as "first". Very general words (Type, Status, Group ...) are never compared, because the
     same code legitimately means different things there.

Every correction is counted and reported in the run log and under the screen. Nothing here calls the model.
"""

import logging

from service import entity_types as et

logger = logging.getLogger(__name__)

# a code + name pair named only by one of these words says nothing about which entity it is
_GENERIC_STEMS = {
    "type", "category", "status", "group", "class", "mode", "method", "level", "reason", "priority", "grade",
    "sub", "parent", "user", "created", "updated", "approved", "modified", "state", "kind", "unit",
}


def _norm(v) -> str:
    return str(v).strip().casefold()


def _pairs(fields: list[dict]) -> dict[str, tuple[str, str]]:
    """{stem: (code field, name field)} for every code + name pair of this screen (AccountCode + AccountName)."""
    keys: dict[str, str] = {}
    names: dict[str, str] = {}
    for f in fields:
        name = f.get("field_name")
        if not name or f.get("kind") not in ("identifier", "name", "picklist", "input"):
            continue
        toks = et.tokens(name)
        if len(toks) < 2:
            continue
        stem = "".join(toks[:-1])
        if toks[-1] in et.KEY_SUFFIX and f.get("kind") in ("identifier", "picklist", "input"):
            keys.setdefault(stem, name)
        elif toks[-1] == "name":
            names.setdefault(stem, name)
    return {s: (keys[s], names[s]) for s in keys if s in names and s not in _GENERIC_STEMS and len(s) > 2}


class Checker:
    def __init__(self) -> None:
        self.canon: dict[tuple[str, str], tuple[str, str]] = {}     # (stem, code) -> (name, screen that decided it)
        self.fixed_entities = 0
        self.fixed_names = 0
        self.orphans = 0

    # ---- what is already known -------------------------------------------

    def seed_universe(self, pools: dict[str, list[dict]]) -> None:
        for t, recs in pools.items():
            for r in recs:
                self.canon.setdefault((t, _norm(r["key"])), (r["name"], "the connected universe"))

    def observe(self, screen: str, fields: list[dict], rows: list[dict]) -> None:
        """Remember the names that go with the codes of a screen that was not generated now (a stored parent), or just was."""
        for stem, (kf, nf) in _pairs(fields).items():
            for row in rows:
                k, n = row.get(kf), row.get(nf)
                if k is None or n is None or str(k).strip() == "" or str(n).strip() == "":
                    continue
                self.canon.setdefault((stem, _norm(k)), (str(n), screen))

    # ---- one screen ---------------------------------------------------------

    def check_screen(
        self, screen: str, fields: list[dict], rows: list[dict], groups: list[dict], pool: dict[str, list[dict]],
    ) -> list[str]:
        """Corrects the rows in place and returns readable notes (empty when everything already agreed)."""
        notes: list[str] = []
        bound: set[str] = set()

        rank = {t: i for i, t in enumerate(et.PRIORITY)}
        fixed_by: dict[str, int] = {}
        orphans_by: dict[str, int] = {}
        own = sorted((g for g in groups if not g.get("ref")), key=lambda g: rank.get(g["type"], 99))
        refs = [g for g in groups if g.get("ref")]
        by_group = {}
        for g in own + refs:
            recs = pool.get(g["type"]) or []
            if recs:
                bound.update(f for f in (g.get("key_field"), g.get("name_field")) if f)
                by_group[id(g)] = ({_norm(r["key"]): r for r in recs}, {_norm(r["name"]): r for r in recs}, recs)

        for i, row in enumerate(rows):
            resolved: dict[str, dict] = {}              # the record each own group of THIS row turned out to be
            for g in own + refs:
                if id(g) not in by_group:
                    continue
                by_key, by_name, recs = by_group[id(g)]
                t, kf, nf = g["type"], g.get("key_field"), g.get("name_field")
                rec = None
                if not g.get("ref"):
                    for r0 in resolved.values():        # a department follows the employee it belongs to
                        target = (r0.get("attrs") or {}).get(t)
                        if target and _norm(target) in by_name:
                            rec = by_name[_norm(target)]
                            break
                if rec is None:
                    rec = by_key.get(_norm(row.get(kf))) if kf and row.get(kf) not in (None, "") else None
                if rec is None and nf and row.get(nf) not in (None, ""):
                    rec = by_name.get(_norm(row.get(nf)))
                if rec is None:
                    rec = recs[i % len(recs)]
                    orphans_by[t] = orphans_by.get(t, 0) + 1
                if not g.get("ref"):
                    resolved[t] = rec
                want = {}
                if kf:
                    want[kf] = rec["key"]
                if nf:
                    want[nf] = rec["name"]
                for field, attr in (g.get("attr_fields") or {}).items():
                    if (rec.get("attrs") or {}).get(attr) not in (None, ""):
                        want[field] = rec["attrs"][attr]
                for field, value in want.items():
                    if row.get(field) != value:
                        row[field] = value
                        fixed_by[t] = fixed_by.get(t, 0) + 1

        for t in sorted(set(fixed_by) | set(orphans_by)):
            label = et.label(t).lower()
            self.fixed_entities += fixed_by.get(t, 0)
            self.orphans += orphans_by.get(t, 0)
            notes.append(
                f"{et.label(t)}: {fixed_by.get(t, 0)} value(s) were corrected to match the connected {label} record"
                + (f"; {orphans_by[t]} row(s) had no matching {label} record and now use a real one." if orphans_by.get(t) else ".")
            )

        # same code, different name (fields already bound to the universe were just made right)
        for stem, (kf, nf) in _pairs(fields).items():
            if kf in bound and nf in bound:
                continue
            fixed = 0
            source = None
            for row in rows:
                k, n = row.get(kf), row.get(nf)
                if k is None or str(k).strip() == "":
                    continue
                known = self.canon.get((stem, _norm(k)))
                if known and known[1] != screen and n is not None and _norm(n) != _norm(known[0]):
                    row[nf] = known[0]
                    fixed += 1
                    source = known[1]
            if fixed:
                self.fixed_names += fixed
                notes.append(f"{nf}: {fixed} name(s) did not match the {kf} they sit next to on {source}; they now agree.")

        self.observe(screen, fields, rows)
        return notes

    def totals(self) -> str | None:
        n = self.fixed_entities + self.fixed_names
        if not n and not self.orphans:
            return None
        return (
            f"Consistency check: {self.fixed_entities} entity value(s) and {self.fixed_names} name(s) were corrected so that the same code "
            f"always shows the same name" + (f"; {self.orphans} row(s) pointed at an entity that does not exist." if self.orphans else ".")
        )