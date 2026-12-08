"""
Which record of the connected universe each row of a screen carries. Pure code (no database, no model call), so the
result is the same every time and a model cannot get it wrong.

  - A master screen (Employee Master) IS its entity: row k is the k-th record of the universe (in "add rows" mode the
    records not yet used).
  - Any other screen is about one entity (the first bound kind in entity_types.PRIORITY, an employee before a branch)
    and spreads its rows over that kind's records. The other bound kinds follow the record: an employee's row shows the
    employee's own department and branch; a kind the record does not point at is spread independently.
  - A reference (ReportingManagerName) is another record of its kind, never the row's own.

bindings are the groups made by relationship_planner.entity_bindings():
  {"type", "ref", "key_field", "name_field", "attr_fields": {field: attr}, "rel_key_fields": {field: attr}}
pool is {entity type: [{"key", "name", "attrs"}]}.
"""

import hashlib
import math

from service import entity_types as et


def _norm(v) -> str:
    return str(v).strip().casefold()


def _shift(seed: str, tag: str, n: int) -> int:
    return int(hashlib.sha256(f"{seed}|{tag}".encode("utf-8")).hexdigest()[:8], 16) % max(n, 1)


def _stride(n: int) -> int:
    """A step that visits every record before repeating one (coprime with the pool size)."""
    for s in (7, 11, 13, 5, 3, 2, 1):
        if math.gcd(s, n) == 1:
            return s
    return 1


def _values(group: dict, rec: dict, pool: dict[str, list[dict]]) -> dict:
    out: dict = {}
    if group.get("key_field"):
        out[group["key_field"]] = rec["key"]
    if group.get("name_field"):
        out[group["name_field"]] = rec["name"]
    attrs = rec.get("attrs") or {}
    for field, attr in (group.get("attr_fields") or {}).items():
        v = attrs.get(attr)
        if v not in (None, ""):
            out[field] = v
    for field, attr in (group.get("rel_key_fields") or {}).items():
        target = attrs.get(attr)
        if target:
            for r in pool.get(attr) or []:
                if _norm(r["name"]) == _norm(target):
                    out[field] = r["key"]
                    break
    return out


def assign_rows(
    bindings: list[dict],
    pool: dict[str, list[dict]],
    total: int,
    *,
    master: str | None = None,
    skip_keys=(),
    seed: str = "",
) -> list[dict]:
    """One {field: value} dict per row (row k of the screen). [] when nothing can be assigned."""
    if total <= 0 or not bindings:
        return []
    own = [g for g in bindings if not g.get("ref") and pool.get(g["type"])]
    refs = [g for g in bindings if g.get("ref") and pool.get(g["type"])]
    if not own and not refs:
        return []
    rank = {t: i for i, t in enumerate(et.PRIORITY)}
    own.sort(key=lambda g: (0 if g["type"] == master else 1, rank.get(g["type"], 99)))

    taken = {_norm(k) for k in skip_keys}
    master_seq: list[int] | None = None
    if master and own and own[0]["type"] == master:
        recs = pool[master]
        master_seq = [i for i, r in enumerate(recs) if _norm(r["key"]) not in taken] or list(range(len(recs)))

    by_name = {t: {_norm(r["name"]): i for i, r in enumerate(recs)} for t, recs in pool.items()}
    out: list[dict] = []
    for k in range(total):
        picked: dict[str, int] = {}
        row: dict = {}
        for gi, g in enumerate(own):
            t, recs = g["type"], pool[g["type"]]
            n = len(recs)
            idx = None
            if gi == 0:
                idx = master_seq[k % len(master_seq)] if master_seq else (_shift(seed, t, n) + k * _stride(n)) % n
            else:
                for pt, pi in picked.items():            # follow a record that points at this kind (employee -> department)
                    target = (pool[pt][pi].get("attrs") or {}).get(t)
                    if target and _norm(target) in by_name.get(t, {}):
                        idx = by_name[t][_norm(target)]
                        break
                if idx is None:
                    idx = (_shift(seed, t, n) + k * _stride(n)) % n
            picked[t] = idx
            row.update(_values(g, recs[idx], pool))
        for ri, g in enumerate(refs):
            t, recs = g["type"], pool[g["type"]]
            n = len(recs)
            if t in picked and n > 1:
                idx = (picked[t] + 1 + ri) % n           # another record of the same kind
            else:
                idx = (_shift(seed, "|".join(g["ref"]) + t, n) + k * _stride(n)) % n
            row.update(_values(g, recs[idx], pool))
        out.append(row)
    return out


def apply(rows: list[dict], assignments: list[dict]) -> int:
    """Write the assigned values into the rows (row k gets assignment k). Returns how many cells were changed."""
    changed = 0
    for row, values in zip(rows, assignments):
        for field, value in values.items():
            if row.get(field) != value:
                row[field] = value
                changed += 1
    return changed


def describe(bindings: list[dict], assignments: list[dict], master: str | None) -> list[dict]:
    """What the page shows under a screen: which entity each group is linked to, which fields, how many records are used."""
    out = []
    for g in bindings:
        fields = [f for f in [g.get("key_field"), g.get("name_field"), *(g.get("attr_fields") or {}), *(g.get("rel_key_fields") or {})] if f]
        keys = {a[g["key_field"]] for a in assignments if g.get("key_field") and g["key_field"] in a} or \
               {a[g["name_field"]] for a in assignments if g.get("name_field") and g["name_field"] in a}
        role = "reference" if g.get("ref") else ("master" if g["type"] == master else "linked")
        out.append({"type": g["type"], "label": et.label(g["type"]), "role": role, "fields": fields, "records": len(keys)})
    return out