"""
The REAL JSON type of an APM field, learned from APM's own errors.

Why this exists
---------------
APM's swagger says what a field SHOULD be; the server's real DTO sometimes disagrees. Example: swagger calls
UserQuantityFormat a number, the real DTO wants text, and APM answers

    HTTP 400  {"Errors": {"UserQuantityFormat": ["Cannot get the value of a token type 'Number' as a string."]}}

That sentence says exactly what to fix. The field's real type is stored (Postgres, with a memory fallback, the same way
service/column_limits.py stores widths), applied by tools/row_mapper.py BEFORE the next push, and so the same mistake is
never made twice, for any user.

Types are kept as five plain families: string | integer | number | boolean | datetime.

Nothing here raises into the caller: a failure just means "nothing learned".
"""

import logging
import re
from datetime import datetime, timezone

from service import apm_errors, column_limits
from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

TYPES = ("string", "integer", "number", "boolean", "datetime")

_MEMORY: dict[str, dict[str, str]] = {}  # schema_norm -> {field_norm: type}   (used when Postgres is unavailable)


# ---------------------------------------------------------------------------
# Learned types (Postgres, with a memory fallback)
# ---------------------------------------------------------------------------

async def load(schema_name: str | None) -> dict[str, str]:
    """{normalised field name: real JSON type} learned so far for this APM schema."""
    if not schema_name:
        return {}
    key = column_limits.norm(schema_name)
    out = dict(_MEMORY.get(key, {}))
    try:
        async with get_pool().acquire() as conn:
            rows = await conn.fetch("SELECT field_norm, json_type FROM ddpa_field_types WHERE schema_norm = $1", key)
        for r in rows:
            out[r["field_norm"]] = r["json_type"]
    except Exception as e:  # noqa: BLE001
        logger.warning("field_types.load failed (continuing with in-memory types only): %s", e)
    return out


async def learn(schema_name: str | None, field_name: str, json_type: str, source: str = "apm_error") -> None:
    """Remember that `field_name` of `schema_name` really is a `json_type` for APM."""
    if not schema_name or not field_name or json_type not in TYPES:
        return
    skey, fkey = column_limits.norm(schema_name), column_limits.norm(field_name)
    _MEMORY.setdefault(skey, {})[fkey] = json_type
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ddpa_field_types (schema_norm, field_norm, schema_name, field_name, json_type, learned_from)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (schema_norm, field_norm) DO UPDATE SET
                    json_type = EXCLUDED.json_type,
                    learned_from = EXCLUDED.learned_from,
                    updated_at = NOW()
                """,
                skey, fkey, schema_name, field_name, json_type, source,
            )
        logger.info("field_types: learned %s.%s is really a %s (%s)", schema_name, field_name, json_type, source)
    except Exception as e:  # noqa: BLE001
        logger.warning("field_types.learn failed (kept in memory only): %s", e)


# ---------------------------------------------------------------------------
# Reading APM's answer
# ---------------------------------------------------------------------------

# System.Text.Json:  Cannot get the value of a token type 'Number' as a string.   (we sent a Number, APM wants a string)
_TOKEN = re.compile(r"cannot get the value of a token type '(?P<got>\w+)' as an? (?P<wants>\w+)", re.IGNORECASE)
# System.Text.Json:  The JSON value could not be converted to System.Int32. Path: $.UserLevel | LineNumber: 0 | ...
_CONVERT = re.compile(
    r"could not be converted to (?:System\.)?(?P<net>[\w<>?.,]+?)\.?\s*Path:\s*\$?\.?(?P<path>[\w.\[\]]+)", re.IGNORECASE
)
# Newtonsoft:  Error converting value 2 to type 'System.String'. Path 'UserQuantityFormat', line 1
_NEWTONSOFT = re.compile(
    r"error converting value .*? to type '(?:System\.)?(?P<net>[\w<>?.,`\[\]]+)'\.\s*Path\s*'(?P<path>[\w.\[\]]+)'", re.IGNORECASE
)

_FROM_WORD = {
    "string": "string",
    "number": "number", "int32": "integer", "int64": "integer", "int16": "integer", "byte": "integer", "integer": "integer",
    "long": "integer", "int": "integer", "decimal": "number", "double": "number", "single": "number", "float": "number",
    "boolean": "boolean", "bool": "boolean", "true": "boolean", "false": "boolean",
    "datetime": "datetime", "datetimeoffset": "datetime", "dateonly": "datetime", "date": "datetime",
    "guid": "string",
}


def _family(word: str) -> str | None:
    w = re.sub(r"[?<>\[\]`\d]*$", "", (word or "").lower().split(".")[-1])
    return _FROM_WORD.get(w) or _FROM_WORD.get((word or "").lower())


def _find_body_field(body: dict, name: str) -> str | None:
    """The key of `body` that an error's field name refers to ('$.userName', 'UserName[0]' -> 'UserName')."""
    clean = re.sub(r"\[\d+\]", "", name or "").replace("$.", "").split(".")[-1]
    target = column_limits.norm(clean)
    if not target:
        return None
    for k in body:
        if column_limits.norm(k) == target:
            return k
    return None


def parse_mismatches(response, body: dict) -> list[dict]:
    """[{field, wants, got}] for every 'wrong kind of value' error APM reported.

    field -- the key of `body` that holds the offending value
    wants -- the family APM really wants (string | integer | number | boolean | datetime)
    got   -- what we sent, as APM named it ('Number'), or None"""
    found: list[dict] = []
    seen: set[tuple] = set()

    def add(field_name: str | None, wants: str | None, got: str | None):
        if not field_name or not wants:
            return
        key = _find_body_field(body, field_name)
        if key and (key, wants) not in seen:
            seen.add((key, wants))
            found.append({"field": key, "wants": wants, "got": got})

    # 1. {Field: [messages]} -- the field is the key
    for field, message in apm_errors.field_errors(response):
        m = _TOKEN.search(message)
        if m:
            add(field, _family(m.group("wants")), m.group("got"))
            continue
        for rx in (_CONVERT, _NEWTONSOFT):
            m = rx.search(message)
            if m:
                add(m.group("path"), _family(m.group("net")), None)
                break

    # 2. Any other sentence that names its own path
    for text in apm_errors.collect_errors(response):
        for rx in (_CONVERT, _NEWTONSOFT):
            m = rx.search(text)
            if m:
                add(m.group("path"), _family(m.group("net")), None)
    return found


# ---------------------------------------------------------------------------
# Putting a value into its real type
# ---------------------------------------------------------------------------

def _as_text(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def coerce(value, wants: str):
    """`value` as the JSON family `wants`. Returns the value unchanged when it cannot be converted safely (so a wrong
    guess never turns a good value into nothing)."""
    if value is None or wants not in TYPES:
        return value
    try:
        if wants in ("string", "datetime"):
            return value if isinstance(value, str) else _as_text(value)
        if wants == "integer":
            if isinstance(value, bool):
                return int(value)
            if isinstance(value, int):
                return value
            if isinstance(value, float):
                return int(value) if value.is_integer() else value
            if isinstance(value, str) and value.strip():
                f = float(value.strip())
                return int(f) if f.is_integer() else value
            return value
        if wants == "number":
            if isinstance(value, bool):
                return float(int(value))
            if isinstance(value, (int, float)):
                return value
            if isinstance(value, str) and value.strip():
                f = float(value.strip())
                return int(f) if f.is_integer() and "." not in value else f
            return value
        if wants == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            if isinstance(value, str):
                v = value.strip().lower()
                if v in ("true", "1", "yes", "y"):
                    return True
                if v in ("false", "0", "no", "n"):
                    return False
            return value
    except (ValueError, TypeError):
        return value
    return value


def same_kind(value, wants: str) -> bool:
    """Is `value` already in the family `wants`?"""
    if wants in ("string", "datetime"):
        return isinstance(value, str)
    if wants == "boolean":
        return isinstance(value, bool)
    if wants in ("integer", "number"):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")