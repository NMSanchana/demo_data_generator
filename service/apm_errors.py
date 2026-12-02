"""
Reading APM's answer to a failed save, and saying what went wrong in plain words.

APM reports a failure in three different shapes, and the real reason can sit in any of them:

  1. The HTTP-200 envelope:   {"Status": 400, "Body": {"GeneralErrors": ["String or binary data would be truncated ..."]}}
  2. The HTTP-400 error body: {"StatusCode": 400, "Message": "One or more errors occurred!",
                               "Errors": {"UserQuantityFormat": ["Cannot get the value of a token type 'Number' as a string."]}}
     (the key can be "Errors" or "errors", and the value a dict of {field: [messages]} or a plain list)
  3. A plain text body.

`collect_errors` turns all of them into one list of short sentences ("Field: message"), `field_errors` keeps the
{field: message} pairs, and `hints` adds one plain-language explanation per known kind of database error.

The parsers for the three families that can be put right automatically (CHECK constraint, NULL column, wrong JSON
type) live next to the code that fixes them; this module only holds what is shared: reading, and the column locator.

Nothing here raises into the caller.
"""

import re

from service import column_limits

_GENERIC_MESSAGES = {"one or more errors occurred!", "one or more errors occurred", "bad request", "validation failed"}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\r\n]+", " ", text or "")).strip()


def field_errors(response) -> list[tuple[str, str]]:
    """[(field, message)] from an Errors / errors dict ({Field: ["message", ...]}). Empty for every other shape."""
    out: list[tuple[str, str]] = []
    if not isinstance(response, dict):
        return out
    for key in ("Errors", "errors"):
        node = response.get(key)
        if isinstance(node, dict):
            for field, messages in node.items():
                if isinstance(messages, str):
                    messages = [messages]
                if isinstance(messages, list):
                    for m in messages:
                        if isinstance(m, str) and m.strip():
                            out.append((str(field), _clean(m)))
    return out


def collect_errors(response) -> list[str]:
    """Every error sentence in APM's answer, whatever its shape, without duplicates. Field errors read 'Field: message'."""
    out: list[str] = list(column_limits.general_errors(response))

    for field, message in field_errors(response):
        out.append(f"{field}: {message}")

    if isinstance(response, dict):
        for key in ("Errors", "errors"):
            node = response.get(key)
            if isinstance(node, list):
                out.extend(_clean(x) for x in node if isinstance(x, str) and x.strip())
        # The headline message is only worth showing when it says more than "One or more errors occurred!".
        for key in ("Message", "message", "title", "detail", "error"):
            v = response.get(key)
            if isinstance(v, str) and v.strip() and _clean(v).casefold() not in _GENERIC_MESSAGES:
                out.append(_clean(v))

    cleaned: list[str] = []
    for e in out:
        c = _clean(e)
        if c and c not in cleaned:
            cleaned.append(c)

    # Only the generic headline and nothing else: show it rather than nothing.
    if not cleaned and isinstance(response, dict):
        for key in ("Message", "message", "title"):
            v = response.get(key)
            if isinstance(v, str) and v.strip():
                return [_clean(v)]
    return cleaned


# ---------------------------------------------------------------------------
# SQL Server messages that name a table and a column
# ---------------------------------------------------------------------------

_CHECK = re.compile(
    r"conflicted with the CHECK constraint\s+\"(?P<constraint>[^\"]+)\"(?:\.\s*The conflict occurred in database\s+\"(?P<db>[^\"]*)\""
    r"(?:,\s*table\s+\"(?P<table>[^\"]*)\")?(?:,\s*column\s+'(?P<column>[^']*)')?)?",
    re.IGNORECASE,
)
_FOREIGN = re.compile(
    r"conflicted with the FOREIGN KEY constraint\s+\"(?P<constraint>[^\"]+)\"(?:\.\s*The conflict occurred in database\s+\"(?P<db>[^\"]*)\""
    r"(?:,\s*table\s+\"(?P<table>[^\"]*)\")?(?:,\s*column\s+'(?P<column>[^']*)')?)?",
    re.IGNORECASE,
)
_NULL = re.compile(
    r"cannot insert the value NULL into column\s+'(?P<column>[^']+)'(?:,\s*table\s+'(?P<table>[^']*)')?",
    re.IGNORECASE,
)


def _table_short(table: str | None) -> str:
    """'TRANSACTIONTEST.dbo.MLEAVE' / 'dbo.MLEAVE' -> 'MLEAVE'."""
    return (table or "").replace('"', "").replace("[", "").replace("]", "").split(".")[-1]


def _column_from_constraint(constraint: str | None) -> str | None:
    """CKMLEAVE_SOURCETYPE -> SOURCETYPE (the part after the last underscore) when the message gave no column."""
    if constraint and "_" in constraint:
        return constraint.rsplit("_", 1)[-1]
    return None


def parse_checks(errors: list[str]) -> list[dict]:
    """[{constraint, table, column}] for every CHECK-constraint violation."""
    found = []
    for e in errors or []:
        m = _CHECK.search(e)
        if m:
            column = m.group("column") or _column_from_constraint(m.group("constraint"))
            found.append({"constraint": m.group("constraint"), "table": _table_short(m.group("table")), "column": column})
    return found


def parse_foreign_keys(errors: list[str]) -> list[dict]:
    """[{constraint, table (the PARENT table), column}] for every FOREIGN-KEY violation."""
    found = []
    for e in errors or []:
        m = _FOREIGN.search(e)
        if m:
            found.append({"constraint": m.group("constraint"), "table": _table_short(m.group("table")), "column": m.group("column")})
    return found


def parse_nulls(errors: list[str]) -> list[dict]:
    """[{table, column}] for every 'Cannot insert the value NULL into column' error."""
    found = []
    for e in errors or []:
        m = _NULL.search(e)
        if m:
            found.append({"table": _table_short(m.group("table")), "column": m.group("column")})
    return found


# ---------------------------------------------------------------------------
# Which APM field is a database column?
# ---------------------------------------------------------------------------

def locate_schema_field(field_names: list[str], column: str | None, table: str | None = None) -> str | None:
    """The APM schema field that is stored in database column `column` (SOURCETYPE -> LeaveSourceType).

    The column name is the field name without the screen prefix, so a field whose name ENDS with the column matches.
    Several matches are narrowed by the table name (MLEAVE -> 'leave' + 'sourcetype'); if that does not settle it,
    nothing is guessed and None is returned."""
    col = column_limits.norm(column)
    if not col:
        return None
    names = list(field_names or [])
    exact = [n for n in names if column_limits.norm(n) == col]
    if len(exact) == 1:
        return exact[0]
    ends = [n for n in names if column_limits.norm(n).endswith(col)]
    if len(ends) == 1:
        return ends[0]
    if len(ends) > 1:
        t = column_limits.norm(_table_short(table))
        entities = {t, t[1:]} if t else set()  # MLEAVE -> mleave and leave
        narrowed = [n for n in ends if column_limits.norm(n) in {e + col for e in entities if e}]
        if len(narrowed) == 1:
            return narrowed[0]
    return None


# ---------------------------------------------------------------------------
# Plain-language reasons
# ---------------------------------------------------------------------------

_HINTS = [
    (re.compile(r"string or binary data would be truncated", re.I),
     lambda m: "A text value is longer than its database column allows."),
    (re.compile(r"cannot insert the value null into column\s+'([^']+)'", re.I),
     lambda m: f"Column {m.group(1)} cannot be empty, and nothing was sent for it."),
    (re.compile(r"violation of (?:unique|primary) key constraint", re.I),
     lambda m: "This record's key already exists in APM, so it needs a new key."),
    (_FOREIGN,
     lambda m: (
         "It points at a parent record that is not in APM"
         + (f" (parent table {_table_short(m.group('table'))}, column {m.group('column')})" if m.group("table") and m.group("column") else "")
         + ". Push the parent screen first, or the code it points at does not exist there."
     )),
    (_CHECK,
     lambda m: (
         "A value breaks a rule of the database"
         + (f" (check '{m.group('constraint')}'" + (f" on column {m.group('column')}" if m.group("column") else "") + ")")
         + ", usually a field that only accepts certain codes."
     )),
    (re.compile(r"conversion failed when converting", re.I),
     lambda m: "A value has the wrong type for its column (for example text where a number is needed)."),
    (re.compile(r"arithmetic overflow|numeric to data type", re.I),
     lambda m: "A number is too large, or has too many decimals, for its column."),
    (re.compile(r"cannot get the value of a token type '(\w+)' as an? (\w+)|could not be converted to System\.\w+|error converting value", re.I),
     lambda m: "APM expects a different kind of value here (for example text instead of a number); the system learns this and corrects it."),
]


def hints(errors: list[str]) -> list[str]:
    """One plain-language sentence per known kind of error, without repeats."""
    out: list[str] = []
    for e in errors or []:
        for pattern, make in _HINTS:
            m = pattern.search(e)
            if m:
                h = make(m)
                if h not in out:
                    out.append(h)
    return out


def describe(response) -> str | None:
    """The whole explanation for a failed save: APM's own sentences, then the plain-language hints."""
    errors = collect_errors(response)
    if not errors:
        return None
    text = " | ".join(errors)
    h = hints(errors)
    return text + (" — " + " ".join(h) if h else "")