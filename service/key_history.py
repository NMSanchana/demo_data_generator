"""
History of unique-key (identifier) values, so the generator never hands out a value that is already taken.

Why it exists: the generator used to start every "New version" from scratch, so it produced DomainCode HLTH-001 again
even though APM already held it from an earlier generation (UNIQUE KEY violation on push). Now every value ever
generated or pushed is remembered, and the next generation reads that memory first.

Two places are read (both never raise; a failed read just means less history, and the code-level check in
steps/identifier_dedup.py still guarantees uniqueness inside the new batch):

  1. every version of the screen in THIS profile's database (v1, v2 ... not only the current one), which also covers
     data generated before this history table existed;
  2. the shared table ddpa_used_keys, which holds values generated or pushed by ANY profile and values APM itself
     reported as duplicates.

Written to:
  - after a generation is stored      -> record_generated()  (source "generated")
  - after a row is pushed to APM      -> record_pushed()     (source "pushed")
  - when APM rejects a row as a duplicate key -> record_duplicate_from_error() (source "apm_duplicate")

APM is never queried here (by design): history only.
"""

import logging
import re

from service import column_limits, run_store, unique_fields
from service.postgres_client import get_pool
from service.profile_db import screen_key
from tools.schema_parser import _classify_by_name

logger = logging.getLogger(__name__)

MAX_VALUES_PER_FIELD = 100_000


def norm(value) -> str:
    """How two values are compared: trimmed and case-insensitive (the APM database ignores case)."""
    return str(value).strip().casefold()


def screen_keys(screen_id: str | None, screen_name: str | None) -> list[str]:
    """The keys a screen can be stored under: its KMS id, else its name (always upper case)."""
    keys = [screen_key(screen_id, screen_name)]
    if screen_name and str(screen_name).strip().upper() not in keys:
        keys.append(str(screen_name).strip().upper())
    return keys


def identifier_field_names(fields: list[dict]) -> list[str]:
    """The fields whose values are remembered and kept out of the next generation: identifiers (…Code, …Id, …No),
    fields learned to be unique keys from APM's own errors (marked "unique", e.g. UOMName), and plain name fields that do
    not point at a parent screen (a lookup's display name repeats on purpose, so it is left out)."""
    out = []
    for f in fields or []:
        name = f.get("field_name")
        if not name:
            continue
        if f.get("kind") == "identifier" or f.get("unique") or (f.get("kind") == "name" and not f.get("fk_table")):
            out.append(name)
    return out


def identifier_names_in_row(row: dict, learned_unique: set[str] | None = None, lookup_fields: set[str] | None = None) -> list[str]:
    """Used when only a row is known (the push): which of its fields hold unique-key values: identifiers, fields learned
    to be unique (learned_unique = normalised names), and plain name fields that are not lookups (lookup_fields)."""
    learned_unique = learned_unique or set()
    lookup_fields = lookup_fields or set()
    out = []
    for k in row:
        if not isinstance(k, str):
            continue
        kind = _classify_by_name(k, "")
        if kind == "identifier" or column_limits.norm(k) in learned_unique or (kind == "name" and k not in lookup_fields):
            out.append(k)
    return out


# ── reading ──────────────────────────────────────────────────────────────────

async def used_identifiers(profile_id: str, screen_id: str | None, screen_name: str | None, field_names: list[str]) -> dict[str, list[str]]:
    """{field name: [every value already used]} from the history described above. Never raises."""
    names = [n for n in dict.fromkeys(field_names or []) if n]
    out: dict[str, dict[str, str]] = {n: {} for n in names}   # {field: {normalised value: original value}}
    if not names:
        return {}
    keys = screen_keys(screen_id, screen_name)

    # 1. every version of this screen in the profile's own database
    try:
        pool = await run_store._profile_pool(profile_id)  # noqa: SLF001 -- same package
        if pool is not None:
            async with pool.acquire() as conn:
                for key in keys:
                    for name in names:
                        found = await conn.fetch(
                            "SELECT DISTINCT r.data ->> $2::text AS v FROM dd_rows r "
                            "JOIN dd_screen_versions sv ON sv.id = r.screen_version_id "
                            "WHERE sv.screen_key = $1 AND (r.data ->> $2::text) IS NOT NULL LIMIT $3",
                            key, name, MAX_VALUES_PER_FIELD,
                        )
                        for rec in found:
                            out[name].setdefault(norm(rec["v"]), rec["v"])
    except Exception:  # noqa: BLE001
        logger.exception("key_history: could not read the earlier versions of %s for profile %s", screen_name, profile_id)

    # 2. values generated / pushed by any profile, and values APM reported as duplicates
    try:
        async with get_pool().acquire() as conn:
            found = await conn.fetch(
                "SELECT DISTINCT field_name, value FROM ddpa_used_keys WHERE screen_key = ANY($1::text[]) "
                "AND field_name = ANY($2::text[]) LIMIT $3",
                keys, names, MAX_VALUES_PER_FIELD * max(1, len(names)),
            )
            for rec in found:
                out[rec["field_name"]].setdefault(norm(rec["value"]), rec["value"])
    except Exception:  # noqa: BLE001
        logger.exception("key_history: could not read the shared key history for %s", screen_name)

    return {n: list(v.values()) for n, v in out.items() if v}


# ── writing ──────────────────────────────────────────────────────────────────

async def _record(profile_id: str | None, key: str, values_by_field: dict[str, list], source: str) -> int:
    rows = [
        (key, field, str(v).strip(), norm(v), source, profile_id)
        for field, values in values_by_field.items() for v in values
        if v is not None and str(v).strip() != ""
    ]
    if not rows:
        return 0
    async with get_pool().acquire() as conn:
        await conn.executemany(
            "INSERT INTO ddpa_used_keys (screen_key, field_name, value, value_norm, source, profile_id) "
            "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (screen_key, field_name, value_norm, source) DO NOTHING",
            rows,
        )
    return len(rows)


async def record_generated(profile_id: str, results: list) -> None:
    """Remember the identifier values of every screen that was just generated (ScreenResult objects). Never raises."""
    try:
        total = 0
        for r in results:
            if r.status != "ok" or getattr(r, "reused", False) or not r.rows:
                continue
            names = identifier_field_names(r.fields)
            values = {n: [row.get(n) for row in r.rows] for n in names}
            total += await _record(profile_id, screen_key(r.screen_id, r.screen), values, "generated")
        if total:
            logger.info("key_history: remembered %d generated identifier value(s) for profile %s", total, profile_id)
    except Exception:  # noqa: BLE001
        logger.exception("key_history: could not record the generated identifiers of profile %s", profile_id)


async def record_pushed(
    profile_id: str | None, screen_id: str | None, screen_name: str, row: dict,
    learned_unique: set[str] | None = None, lookup_fields: set[str] | None = None,
) -> None:
    """Remember the unique-key values of a row that APM accepted. Never raises."""
    try:
        values = {n: [row.get(n)] for n in identifier_names_in_row(row, learned_unique, lookup_fields)}
        await _record(profile_id, screen_key(screen_id, screen_name), values, "pushed")
    except Exception:  # noqa: BLE001
        logger.exception("key_history: could not record the pushed identifiers of %s", screen_name)


_DUP_VALUE = re.compile(r"duplicate key value is \(([^)]*)\)", re.IGNORECASE)


async def record_duplicate_from_error(
    profile_id: str | None, screen_id: str | None, screen_name: str, row: dict, message: str, schema_name: str | None = None,
) -> None:
    """APM said a value already exists (UNIQUE KEY violation): remember it, so it is never generated again, and remember
    WHICH FIELD is a unique key, so every later generation treats it as one. The value is read from the message ("The
    duplicate key value is (Kilograms)") and matched to the field of the row that holds it (a name as well as a code).
    Never raises."""
    try:
        if not message or "duplicate key" not in message.lower():
            return
        for dup in unique_fields.parse_duplicates([message]):
            fields = unique_fields.locate_fields(row, dup)
            values = {f: [row.get(f)] for f in fields if row.get(f) is not None}
            if values and await _record(profile_id, screen_key(screen_id, screen_name), values, "apm_duplicate"):
                logger.info("key_history: APM reported %s as already used on %s; it will not be generated again", dup["values"], screen_name)
            for f in fields:
                await unique_fields.learn(schema_name, f, dup.get("constraint"))
    except Exception:  # noqa: BLE001
        logger.exception("key_history: could not record the duplicate reported by APM for %s", screen_name)