import logging

logger = logging.getLogger(__name__)


def dedup_identifiers(
    rows: list[dict],
    fields: list[dict],
    existing_values: dict[str, list[str]] | None = None,
) -> list[dict]:
    """Make every identifier value unique: within the new rows AND, when adding to an existing screen version,
    against the values already stored (existing_values = {field name: [values already used]})."""
    identifier_field_names = [f["field_name"] for f in fields if f.get("kind") == "identifier"]
    if not identifier_field_names:
        return rows
    existing_values = existing_values or {}

    for field_name in identifier_field_names:
        # values already in the database count as taken, so a new row can never repeat one
        seen: set[str] = {str(v) for v in (existing_values.get(field_name) or []) if v is not None}
        for row in rows:
            value = row.get(field_name)
            if value is None:
                continue
            original = str(value)
            candidate = original
            suffix = 2
            while candidate in seen:
                candidate = f"{original}-{suffix}"
                suffix += 1
            if candidate != original:
                logger.info("identifier_dedup_pass: %r duplicated in field %r -- disambiguated to %r", original, field_name, candidate)
                row[field_name] = candidate
            seen.add(candidate)

    return rows