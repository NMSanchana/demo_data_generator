"""
The "is this record active?" flag (IsActive and friends), handled in ONE place.

The generator, the parent-value picker and the APM push all need the same answers, so they all use this module:

  - to_bool(value)              "true" / "1" / 1 / True / "Active" -> True, "false" / "0" / "Inactive" -> False,
                                anything else -> None (unknown). One reading for every spelling.
  - find_field(names)           which field of a screen is its active flag.
  - enforce_majority_active()   generation: most rows active, only a few inactive, real booleans everywhere
                                (never a mix of true / false / 1).
  - filter_active()             a child screen may only point at ACTIVE parent rows.
  - coerce_for_schema()         push: the flag in the type APM's own form uses (integer 1/0, text "1"/"0", boolean).

Nothing here talks to the network or the database.
"""

import os
import re

_TRUE = {"true", "1", "yes", "y", "t", "active", "enabled"}
_FALSE = {"false", "0", "no", "n", "f", "inactive", "disabled"}

# normalised field names that are an active flag (a screen prefix is allowed: SkillDomainIsActive)
_EXACT = {"isactive", "active", "isenabled", "enabled", "activeflag"}


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def active_ratio() -> float:
    """Share of rows generated as active (ACTIVE_ROW_RATIO in .env, default 0.88 = about 9 of 10 rows)."""
    try:
        r = float(os.getenv("ACTIVE_ROW_RATIO", "0.88"))
    except ValueError:
        return 0.88
    return min(1.0, max(0.5, r))


def to_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
        return None
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _TRUE:
            return True
        if v in _FALSE:
            return False
    return None


def is_active_field(name) -> bool:
    n = _norm(name)
    return bool(n) and (n in _EXACT or n.endswith("isactive"))


def find_field(names) -> str | None:
    """The active-flag field among `names`, or None. A plain IsActive wins over a prefixed one."""
    names = [n for n in names if n]
    for n in names:
        if _norm(n) in _EXACT:
            return n
    for n in names:
        if is_active_field(n):
            return n
    return None


def is_active_row(row: dict, field: str) -> bool:
    """A row counts as active unless its flag clearly says false. Unknown / missing = active (nothing says otherwise)."""
    return to_bool(row.get(field)) is not False


def filter_active(rows: list[dict], field: str) -> list[dict]:
    return [r for r in rows if is_active_row(r, field)]


def enforce_majority_active(rows: list[dict], field: str, ratio: float | None = None) -> tuple[int, int] | None:
    """Make the flag of `rows` consistent: real booleans, most rows True, a few False (spread through the list, never the
    first row). Returns (active, inactive), or None when the column is not a plain yes/no flag (then nothing is touched)."""
    n = len(rows)
    if n == 0:
        return None
    if any(r.get(field) not in (None, "") and to_bool(r.get(field)) is None for r in rows):
        return None  # not a yes/no column (for example a status picklist): leave it alone

    ratio = active_ratio() if ratio is None else ratio
    inactive_n = int(n * (1 - ratio) + 0.5)
    inactive_n = min(inactive_n, max(0, n - 1))  # always at least one active row
    inactive_idx: set[int] = set()
    for k in range(inactive_n):
        idx = int((k + 1) * n / (inactive_n + 1))
        inactive_idx.add(min(max(idx, 1), n - 1))
    for i, r in enumerate(rows):
        r[field] = i not in inactive_idx
    return n - len(inactive_idx), len(inactive_idx)


def apm_inverted() -> bool:
    """APM's IsActive works the other way round: 0 = active, 1 = inactive (a record pushed with 1 is hidden from APM's lists).
    ACTIVE_FLAG_INVERTED=0 in .env switches this off. The SCREEN always shows true = active; only the pushed value is flipped."""
    return os.getenv("ACTIVE_FLAG_INVERTED", "1").strip().lower() not in ("0", "false", "no", "off", "")


def _inverted_for(name) -> bool:
    return bool(name) and apm_inverted() and _norm(name).endswith("isactive")


def meaning(name, apm_value) -> bool | None:
    """What a flag value held by APM MEANS (True = active), after APM's own convention."""
    b = to_bool(apm_value)
    if b is None:
        return None
    return (not b) if _inverted_for(name) else b


def coerce_for_schema(value, field_schema: dict | None, name: str | None = None):
    """The flag in the type APM's save form has for it (and in APM's own meaning: see apm_inverted). Values that are not a
    yes/no are returned unchanged."""
    b = to_bool(value)
    if b is None:
        return value
    if _inverted_for(name):
        b = not b
    ftype = (field_schema or {}).get("type")
    if ftype == "boolean":
        return b
    if ftype == "integer":
        return int(b)
    if ftype == "number":
        return float(b)
    if ftype == "string":
        return "1" if b else "0"
    return b