import logging
import re

logger = logging.getLogger(__name__)

# "HLTH-001" -> prefix "HLTH-", number "001", suffix "". The LAST run of digits is the counter.
_PATTERN = re.compile(r"^(?P<prefix>.*?)(?P<num>\d+)(?P<suffix>\D*)$", re.DOTALL)


def _norm(value) -> str:
    """Compared trimmed and case-insensitive: the APM database ignores case, so HLTH-001 and hlth-001 collide."""
    return str(value).strip().casefold()


def _split(value: str):
    m = _PATTERN.match(value)
    return (m.group("prefix"), m.group("num"), m.group("suffix")) if m else None


def dedup_identifiers(
    rows: list[dict],
    fields: list[dict],
    existing_values: dict[str, list[str]] | None = None,
    skip_fields: set[str] | None = None,
) -> list[dict]:
    """Make every identifier (unique key) value unique: within the new rows AND against every value already used
    (existing_values = {field name: [values already used]}, which is the history of earlier generations and pushes).

    A value that is already taken is renumbered in code, continuing the pattern it already follows:
    HLTH-001 with HLTH-001..HLTH-010 taken becomes HLTH-011 (same prefix, same zero padding). A value with no number in
    it gets "-2", "-3" ... appended instead. The first row to use a free value keeps it; only the duplicates change.

    skip_fields are left exactly as they are: fields that carry the records of the connected universe (EmployeeCode on a
    leave request repeats on purpose, and the code of an employee master row must stay the employee's own code)."""
    # identifiers, and fields learned to be unique keys from APM's own errors (marked "unique", e.g. UOMName)
    skip_fields = set(skip_fields or [])
    identifier_field_names = [
        f["field_name"] for f in fields
        if (f.get("kind") == "identifier" or f.get("unique")) and f["field_name"] not in skip_fields
    ]
    code_like = {f["field_name"] for f in fields if f.get("kind") == "identifier"}
    if not identifier_field_names:
        return rows
    existing_values = existing_values or {}

    for field_name in identifier_field_names:
        # values already used count as taken, so a new row can never repeat one
        taken: set[str] = {_norm(v) for v in (existing_values.get(field_name) or []) if v is not None}

        # Pass 1: the first row with a free value keeps it. Every free value is reserved BEFORE any renumbering, so a
        # renumbered row can never land on a value a later row in the same batch is about to keep.
        needs_new: list[dict] = []
        for row in rows:
            value = row.get(field_name)
            if value is None or str(value).strip() == "":
                continue
            key = _norm(value)
            if key in taken:
                needs_new.append(row)
            else:
                taken.add(key)

        if not needs_new:
            continue

        # Highest counter in use per (prefix, suffix) pattern, over history AND this batch.
        highest: dict[tuple[str, str], int] = {}
        for norm_value in taken:
            parts = _split(norm_value)
            if parts:
                k = (parts[0], parts[2])
                highest[k] = max(highest.get(k, 0), int(parts[1]))

        # Pass 2: give each duplicate the next free value of its own pattern.
        for row in needs_new:
            original = str(row[field_name]).strip()
            parts = _split(original)
            candidate = None
            if parts:
                prefix, num, suffix = parts
                k = (prefix.casefold(), suffix.casefold())
                n = highest.get(k, int(num))
                while True:
                    n += 1
                    candidate = f"{prefix}{str(n).zfill(len(num))}{suffix}"
                    if _norm(candidate) not in taken:
                        break
                highest[k] = n
            else:
                sep = "-" if field_name in code_like else " "   # codes get "-2", names read naturally: "Kilograms 2"
                n = 2
                candidate = f"{original}{sep}{n}"
                while _norm(candidate) in taken:
                    n += 1
                    candidate = f"{original}{sep}{n}"
            logger.info("identifier_dedup_pass: %r already used in field %r -- renumbered to %r", original, field_name, candidate)
            row[field_name] = candidate
            taken.add(_norm(candidate))

    return rows