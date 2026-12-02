"""
Which fields of an APM screen are UNIQUE keys, learned from APM's own duplicate errors, and how to make a colliding
value new.

Why this exists
---------------
Unique keys are not only the codes. UOM has UNIQUE KEY 'UKMUOM_UOMNAME', so two UOMs can never share a name either, yet
the name field is not an "identifier" (it does not end in Code / Id / No), so the generator never tracked it. APM tells
us the truth when a push collides:

    Violation of UNIQUE KEY constraint 'UKMUOM_UOMNAME'. Cannot insert duplicate key in object 'dbo.MUOM'.
    The duplicate key value is (Kilograms).

This module
  - parses that message,
  - works out which field of the save body holds the colliding value,
  - remembers that field as unique for the screen's APM schema (Postgres, with a memory fallback), so every later
    generation treats it like a unique key (history, prompt, de-duplication),
  - and builds a NEW value ('Kilograms 2') for the push-time retry.

Nothing here raises into the caller.
"""

import logging
import re

from service import column_limits
from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

_MEMORY: dict[str, set[str]] = {}  # schema_norm -> {field_norm}   (used when Postgres is unavailable)

_DUP_VALUES = re.compile(r"duplicate key value is \((?P<values>.*?)\)\.?(?:\s|$)", re.IGNORECASE | re.DOTALL)
_DUP_CONSTRAINT = re.compile(r"(?:constraint|unique index) '(?P<name>[^']*)'", re.IGNORECASE)
_MAX_VARIANT_TRIES = 1000


def _n(value) -> str:
    """How two values are compared: trimmed and case-insensitive (the APM database ignores case)."""
    return str(value).strip().casefold()


# ---------------------------------------------------------------------------
# Learned unique fields
# ---------------------------------------------------------------------------

async def load(schema_name: str | None) -> set[str]:
    """Normalised names of the fields learned to be unique for this APM schema."""
    if not schema_name:
        return set()
    key = column_limits.norm(schema_name)
    out = set(_MEMORY.get(key, set()))
    try:
        async with get_pool().acquire() as conn:
            rows = await conn.fetch("SELECT field_norm FROM ddpa_unique_fields WHERE schema_norm = $1", key)
        out.update(r["field_norm"] for r in rows)
    except Exception as e:  # noqa: BLE001
        logger.warning("unique_fields.load failed (continuing with in-memory knowledge only): %s", e)
    return out


async def learn(schema_name: str | None, field_name: str, constraint: str | None = None) -> None:
    """Remember that `field_name` of `schema_name` is a unique key."""
    if not schema_name or not field_name:
        return
    skey, fkey = column_limits.norm(schema_name), column_limits.norm(field_name)
    if fkey in _MEMORY.get(skey, set()):
        return
    _MEMORY.setdefault(skey, set()).add(fkey)
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ddpa_unique_fields (schema_norm, field_norm, schema_name, field_name, constraint_name)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (schema_norm, field_norm) DO UPDATE SET constraint_name = COALESCE(EXCLUDED.constraint_name, ddpa_unique_fields.constraint_name),
                                                                    updated_at = NOW()
                """,
                skey, fkey, schema_name, field_name, constraint,
            )
        logger.info("unique_fields: learned that %s.%s is a unique key (%s)", schema_name, field_name, constraint or "no constraint name")
    except Exception as e:  # noqa: BLE001
        logger.warning("unique_fields.learn failed (kept in memory only): %s", e)


def flag_fields(fields: list[dict], learned: set[str]) -> int:
    """Marks the screen's fields that are learned unique keys with "unique": True (in place). Returns how many."""
    n = 0
    for f in fields or []:
        if column_limits.norm(f.get("field_name")) in learned and not f.get("unique"):
            f["unique"] = True
            n += 1
    return n


# ---------------------------------------------------------------------------
# Reading APM's answer
# ---------------------------------------------------------------------------

def parse_duplicates(errors: list[str]) -> list[dict]:
    """[{constraint, values}] for every duplicate-key error. `values` is the list of colliding values (one per key column)."""
    found = []
    for e in errors or []:
        m = _DUP_VALUES.search(e)
        if not m:
            continue
        c = _DUP_CONSTRAINT.search(e)
        values = [v.strip() for v in m.group("values").split(",")]
        found.append({"constraint": c.group("name") if c else None, "values": [v for v in values if v != ""]})
    return found


def locate_fields(body: dict, dup: dict) -> list[str]:
    """The fields of `body` that hold the colliding values. When one value fits several fields (a code and a name that
    happen to be equal), the constraint's own column name (UKMUOM_UOMNAME -> UOMNAME) decides; if that still leaves more
    than one, nothing is guessed."""
    values = [_n(v) for v in dup.get("values") or []]
    if not values:
        return []
    candidates = [
        name for name, v in body.items()
        if v is not None and not isinstance(v, bool) and isinstance(v, (str, int, float)) and _n(v) in values
    ]
    if len(values) == 1 and len(candidates) > 1:
        col = column_limits.norm((dup.get("constraint") or "").split("_")[-1])
        narrowed = [n for n in candidates if col and column_limits.norm(n).endswith(col)]
        if len(narrowed) == 1:
            return narrowed
        return []
    return candidates


# ---------------------------------------------------------------------------
# Making a colliding value new
# ---------------------------------------------------------------------------

def variant(field_name: str, value, limit: int | None, taken: set[str], attempt: int) -> str | None:
    """A new value for a colliding one, within the field's size limit and different from everything in `taken`
    (normalised values already used). 'Kilograms' -> 'Kilograms 2', 'UOM-031' -> 'UOM-031-2'. `attempt` starts at 1 and
    makes a retry use the next number. Returns None when nothing fits."""
    base = str(value).strip()
    if not base:
        return None
    is_code = column_limits.looks_like_code(field_name, base)
    sep = "-" if is_code else " "
    n = attempt + 1
    for _ in range(_MAX_VARIANT_TRIES):
        suffix = f"{sep}{n}"
        if limit and limit > 0:
            room = limit - len(suffix)
            if room < 1:
                cand = str(n)[-limit:]
            else:
                head = column_limits.fit_value(field_name, base, room, is_code) if len(base) > room else base
                cand = f"{head}{suffix}"
        else:
            cand = f"{base}{suffix}"
        if _n(cand) != _n(base) and _n(cand) not in taken:
            return cand
        n += 1
    return None