"""
Field size rules: where they come from, how a value is fitted to them, and how APM's own errors teach us new ones.

Why this exists
---------------
APM's swagger often says nothing about how long a value may be, while the real database column is small (for
example UOM.GstUOMCode is 3 characters, but the swagger lets any text through). The save then fails with
    String or binary data would be truncated in table '...MUOM', column 'GSTUOMCODE'. Truncated value: 'GST'.

Three sources of limits are combined, and the SMALLEST one wins:
  1. KMS / PIE   -- field.maxLength {form, database} (kms_catalog._field_info)
  2. swagger     -- maxLength on the schema property (tools.apm_resolver_fuzzy.extract_schema_fields)
  3. learned     -- widths read out of APM's own truncation errors (this module), kept in Postgres so every user and
                    every restart benefits. Falls back to memory only if Postgres is unavailable.

Nothing here ever raises into the caller: a failure just means "no learned limit".
"""

import logging
import re

from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

_MEMORY: dict[str, dict[str, int]] = {}  # schema_norm -> {field_norm: width}   (used when Postgres is unavailable)

_SEPARATORS = re.compile(r"[\s\-_/.\\]+")
_TRAILING_DIGITS = re.compile(r"^(.*?)(\d+)$", re.S)
_ID_LAST_TOKENS = {"code", "id", "no", "num", "number", "slno", "sno"}


def norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


# ---------------------------------------------------------------------------
# Learned limits (Postgres, with a memory fallback)
# ---------------------------------------------------------------------------

async def load(schema_name: str | None) -> dict[str, int]:
    """{normalised field name: max characters} learned so far for this APM schema."""
    if not schema_name:
        return {}
    key = norm(schema_name)
    out = dict(_MEMORY.get(key, {}))
    try:
        async with get_pool().acquire() as conn:
            rows = await conn.fetch(
                "SELECT field_norm, max_length FROM ddpa_column_limits WHERE schema_norm = $1", key
            )
        for r in rows:
            f, w = r["field_norm"], int(r["max_length"])
            out[f] = min(out.get(f, w), w)
    except Exception as e:  # noqa: BLE001
        logger.warning("column_limits.load failed (continuing with in-memory limits only): %s", e)
    return out


async def learn(schema_name: str | None, field_name: str, width: int, source: str = "apm_error") -> None:
    """Remember that `field_name` of `schema_name` holds at most `width` characters."""
    if not schema_name or not field_name or width < 1:
        return
    skey, fkey = norm(schema_name), norm(field_name)
    known = _MEMORY.setdefault(skey, {})
    known[fkey] = min(known.get(fkey, width), width)
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ddpa_column_limits (schema_norm, field_norm, schema_name, field_name, max_length, learned_from)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (schema_norm, field_norm) DO UPDATE SET
                    max_length = LEAST(ddpa_column_limits.max_length, EXCLUDED.max_length),
                    learned_from = EXCLUDED.learned_from,
                    updated_at = NOW()
                """,
                skey, fkey, schema_name, field_name, int(width), source,
            )
        logger.info("column_limits: learned %s.%s holds at most %d characters (%s)", schema_name, field_name, width, source)
    except Exception as e:  # noqa: BLE001
        logger.warning("column_limits.learn failed (kept in memory only): %s", e)


def _positive_int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def build_limits(fields: list[dict], scalar_fields: dict | None, learned: dict[str, int] | None) -> dict[str, int]:
    """Limits for GENERATED rows: {row field name: max characters}, the smallest of KMS, swagger and learned."""
    scalar_fields = scalar_fields or {}
    learned = learned or {}
    limits: dict[str, int] = {}
    for f in fields or []:
        name = f.get("field_name")
        if not name:
            continue
        found = [
            _positive_int(f.get("max_length")),
            _positive_int((scalar_fields.get(name) or {}).get("maxLength")),
            _positive_int(learned.get(norm(name))),
        ]
        found = [x for x in found if x]
        if found:
            limits[name] = min(found)
    return limits


def code_field_names(fields: list[dict]) -> set[str]:
    return {f["field_name"] for f in fields or [] if f.get("kind") == "identifier"}


def unique_field_names(fields: list[dict]) -> set[str]:
    """Fields whose values must stay unique: identifiers, and fields learned to be unique keys (marked "unique")."""
    return {f["field_name"] for f in fields or [] if f.get("kind") == "identifier" or f.get("unique")}


# ---------------------------------------------------------------------------
# Fitting a value into a limit
# ---------------------------------------------------------------------------

def looks_like_code(field_name: str, value: str) -> bool:
    toks = [t.lower() for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", field_name or "")]
    if toks and toks[-1] in _ID_LAST_TOKENS:
        return True
    v = (value or "").strip()
    return bool(v) and " " not in v and len(v) <= 40 and any(c.isdigit() or c in "-_/" for c in v)


def fit_code(value: str, limit: int) -> str:
    """Shorten a code-like value but keep it recognisable and keep its running number:
    'GST-2' (limit 3) -> 'GS2';  'UOM-005' (limit 3) -> '005'."""
    v = value.strip()
    if len(v) <= limit:
        return v
    squeezed = _SEPARATORS.sub("", v)
    if len(squeezed) <= limit:
        return squeezed
    m = _TRAILING_DIGITS.match(squeezed)
    if m and m.group(2):
        letters, digits = m.group(1), m.group(2)
        if len(digits) >= limit:
            return digits[-limit:]
        return letters[: limit - len(digits)] + digits
    return squeezed[:limit]


def fit_text(value: str, limit: int) -> str:
    """Shorten free text at a word boundary where possible."""
    v = re.sub(r"\s+", " ", value).strip()
    if len(v) <= limit:
        return v
    cut = v[:limit]
    space = cut.rfind(" ")
    if space >= max(1, int(limit * 0.5)):
        cut = cut[:space]
    return cut.rstrip(" ,;:-&/(") or v[:limit]


def fit_value(field_name: str, value, limit: int | None, code_like: bool | None = None):
    """Returns the value unchanged when it already fits (or is not text)."""
    if not limit or limit < 1 or not isinstance(value, str) or len(value) <= limit:
        return value
    is_code = looks_like_code(field_name, value) if code_like is None else code_like
    return fit_code(value, limit) if is_code else fit_text(value, limit)


def fit_rows(
    rows: list[dict],
    limits: dict[str, int],
    code_fields: set[str] | None = None,
    unique_fields: set[str] | None = None,
) -> list[str]:
    """Fits every over-long text value of `rows` IN PLACE. Fitted code values are kept unique inside the batch.
    Returns one plain note per changed value (for the run log)."""
    notes: list[str] = []
    code_fields = code_fields or set()
    unique_fields = unique_fields or set()
    for field, limit in (limits or {}).items():
        if not limit or limit < 1:
            continue
        changed: list[tuple[int, str, str]] = []
        for i, row in enumerate(rows):
            old = row.get(field)
            if isinstance(old, str) and len(old) > limit:
                new = fit_value(field, old, limit, field in code_fields or None)
                if new != old:
                    row[field] = new
                    changed.append((i, old, new))
        if not changed:
            continue
        # a shortened code must not collide with another row's value of the same field
        if field in unique_fields or any(field in code_fields or looks_like_code(field, n) for _, _, n in changed):
            counts: dict[str, int] = {}
            for r in rows:
                k = str(r.get(field)).strip().lower()
                counts[k] = counts.get(k, 0) + 1
            for i, _old, new in changed:
                k = new.strip().lower()
                if counts.get(k, 0) <= 1:
                    continue
                as_code = field in code_fields or looks_like_code(field, new)
                base = _SEPARATORS.sub("", new) if as_code else new
                n = 1
                while True:
                    suffix = str(n) if as_code else f" {n}"
                    cand = base[: max(0, limit - len(suffix))].rstrip() + suffix
                    if counts.get(cand.lower(), 0) == 0:
                        break
                    n += 1
                counts[k] -= 1
                counts[cand.lower()] = 1
                rows[i][field] = cand
        for i, old, _ in changed:
            notes.append(f"Row {i + 1}: {field} '{old}' shortened to '{rows[i][field]}' (the system allows {limit} characters).")
    return notes


# ---------------------------------------------------------------------------
# Reading APM's answer
# ---------------------------------------------------------------------------

_TRUNCATED = re.compile(
    r"truncated in table '(?P<table>[^']*)', column '(?P<column>[^']*)'\.\s*Truncated value: '(?P<value>.*?)'\.(?:\s|$)",
    re.IGNORECASE | re.DOTALL,
)
_TERMINATED = re.compile(r"\s*The statement has been terminated\.?\s*$", re.IGNORECASE)


def _collect_strings(node, out: list[str], depth: int = 0) -> None:
    if depth > 4:
        return
    if isinstance(node, str):
        if node.strip():
            out.append(node)
    elif isinstance(node, list):
        for n in node:
            _collect_strings(n, out, depth + 1)
    elif isinstance(node, dict):
        for v in node.values():
            _collect_strings(v, out, depth + 1)


def general_errors(response) -> list[str]:
    """Every error sentence in APM's envelope: Body.GeneralErrors (and any other text in Body), then ErrorBody /
    ErrorInnerException. This is where APM puts the REAL reason."""
    out: list[str] = []
    if isinstance(response, dict):
        _collect_strings(response.get("Body"), out)
        for key in ("ErrorBody", "ErrorInnerException"):
            v = response.get(key)
            if isinstance(v, str) and v.strip():
                out.append(v)
    elif isinstance(response, str) and response.strip():
        out.append(response)
    cleaned: list[str] = []
    for e in out:
        c = _TERMINATED.sub("", re.sub(r"[\r\n]+", " ", e)).strip()
        if c and c not in cleaned:
            cleaned.append(c)
    return cleaned


def parse_truncations(errors: list[str]) -> list[dict]:
    """[{table, column, value}] for every 'would be truncated' error. `value` is the text APM kept; its length IS the
    column's width (a 3-character column keeps 'GST')."""
    found = []
    for e in errors:
        for m in _TRUNCATED.finditer(e):
            found.append({"table": m.group("table"), "column": m.group("column"), "value": m.group("value")})
    return found


def locate_field(body: dict, column: str, kept: str) -> str | None:
    """Which field of the save body went into database column `column`? The column name is the field name without
    the screen prefix (UOMGstUOMCode -> GSTUOMCODE), and the kept text is the start of the value we sent."""
    longer = [n for n, v in body.items() if isinstance(v, str) and len(v) > len(kept)]
    starts = [n for n in longer if body[n].startswith(kept)]
    pool = starts or longer
    if not pool:
        return None
    col = norm(column)
    exact = [n for n in pool if norm(n) == col]
    if exact:
        return exact[0]
    ends = [n for n in pool if col and norm(n).endswith(col)]
    if len(ends) == 1:
        return ends[0]
    if len(ends) > 1:
        return min(ends, key=len)
    return starts[0] if len(starts) == 1 else None


_HINTS = [
    (re.compile(r"^(?!.*truncated in table '[^']*', column).*string or binary data would be truncated", re.I),
     lambda m: "A text value is longer than its database column allows."),
    (re.compile(r"cannot insert the value null into column '([^']+)'", re.I),
     lambda m: f"Column {m.group(1)} is required but nothing was sent for it."),
    (re.compile(r"violation of (?:unique|primary) key constraint", re.I),
     lambda m: "This record's key already exists in APM, so it needs a new key."),
    (re.compile(r"foreign key constraint", re.I),
     lambda m: "It points at a parent record that does not exist in APM yet; push the parent screen first."),
    (re.compile(r"conversion failed when converting", re.I),
     lambda m: "A value has the wrong type for its column (for example text where a number is needed)."),
    (re.compile(r"arithmetic overflow|numeric to data type", re.I),
     lambda m: "A number is too large, or has too many decimals, for its column."),
]


def hints_for(errors: list[str]) -> list[str]:
    out: list[str] = []
    for e in errors:
        for pattern, make in _HINTS:
            m = pattern.search(e)
            if m:
                h = make(m)
                if h not in out:
                    out.append(h)
    return out