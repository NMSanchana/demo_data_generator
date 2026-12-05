import hashlib
import logging
import re
from difflib import SequenceMatcher

from service import active_flags, column_limits, field_types
from service import learned_values as lv
from tools import apm_resolver_fuzzy as fuzzy

logger = logging.getLogger(__name__)

_LAST_RESORT_CEILING = 8

def _best_label_match(value: str, labels: list[str]) -> int | None:
    """Fuzzy-match generated text against a list of real labels and return
    the matching index, or None if nothing is a plausible match."""
    best_index, best_score = None, 0.0
    lower_value = value.lower()
    for i, label in enumerate(labels):
        score = SequenceMatcher(None, lower_value, str(label).lower()).ratio()
        if score > best_score:
            best_index, best_score = i, score
    return best_index if best_score >= 0.3 else None


def _stable_index_for_text(value: str, modulus: int) -> int:
    """Deterministic pseudo-random index derived from text. Same text
    always maps to the same index, within [0, modulus)."""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return int(digest, 16) % modulus


class InvalidOption(ValueError):
    """The row holds something that is not one of the field's real options."""


def _coerce_value(field_name: str, value, field_schema: dict, codes: dict | None = None):
    field_schema = field_schema or {}
    field_type = field_schema.get("type")
    field_format = field_schema.get("format")

    # A closed list from PIE (DomainType: Production 0, Quality 1, Maintenance 2, General 3). What the screen shows is what is
    # pushed: the label is turned into ITS code, a code already in the row is kept, and anything else is refused. It is never
    # guessed (the old hash-based guess is how 'Select Type' and numbers like 6, 7, 8 reached APM).
    if codes and not _is_empty(value):
        key = str(value).strip().casefold()
        if key in codes:
            return _convert_code(codes[key], field_type)
        for code in codes.values():
            if str(code).strip().casefold() == key:
                return _convert_code(code, field_type)
        raise InvalidOption(f"'{value}' is not one of the valid options ({', '.join(sorted({str(k) for k in codes}))})")

    # The exact code of the option shown in the row (PIE: 2 = "Direct Income"). Used before any guessing.
    if codes and isinstance(value, str) and value.strip().casefold() in codes:
        code = codes[value.strip().casefold()]
        if field_type == "integer":
            try:
                return int(code)
            except (TypeError, ValueError):
                pass
        elif field_type in ("number",):
            try:
                return float(code)
            except (TypeError, ValueError):
                pass
        elif field_type == "string":
            return str(code)
        else:
            return code

    if field_type == "integer" and isinstance(value, bool):
        return int(value)

    if field_type == "integer" and isinstance(value, str) and not value.strip():
        return None  # an empty cell stays empty: it is reported as missing when the field is required, never invented

    if field_type == "integer" and isinstance(value, str):
        # A numeric string ("42") is a legitimate integer value — just cast it.
        try:
            return int(value)
        except ValueError:
            pass

        # Tier 2 — real enum labels straight from the swagger spec, when present.
        enum_labels = field_schema.get("enum_labels")
        enum_values = field_schema.get("enum")
        if enum_labels:
            match_index = _best_label_match(value, enum_labels)
            if match_index is not None:
                if enum_values and match_index < len(enum_values):
                    return enum_values[match_index]
                return match_index

        # Tier 3 — genuinely no label match found. Still, if we know the
        # field's real enum domain (e.g. DomainType: 0-4), a guess MUST
        # stay inside that domain or APM will reject the save outright
        # ("DomainType must be 0-4 ...") -- worse than just being
        # semantically wrong. Only fall back to the generic ceiling when
        # nothing about the field's valid range is known at all.
        # Never guess: a made-up number is a wrong value in APM that looks right on screen.
        if enum_values:
            raise InvalidOption(f"'{value}' matches none of the values APM accepts here ({', '.join(map(str, enum_values))})")
        raise InvalidOption(f"'{value}' is text, but APM wants a number here and nothing says which number it stands for")

    if field_type == "number" and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            logger.warning("row_mapper: field %r expected number, got %r — dropping", field_name, value)
            return None

    if field_type == "boolean" and isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")

    return value


def _convert_code(code, field_type):
    try:
        if field_type == "integer":
            return int(code)
        if field_type == "number":
            return float(code)
    except (TypeError, ValueError):
        pass
    return str(code) if field_type == "string" else code


def _is_empty(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _validate_constraints(field_name: str, value, field_schema: dict) -> None:
    """Safety-net check (log only, never mutates/truncates/blocks) against
    the maxLength/minLength/pattern/minimum/maximum constraints swagger
    already carries per field — same "log honestly, don't pretend" style
    as the enum-guessing branch in _coerce_value above."""
    if value is None:
        return

    max_length = field_schema.get("maxLength")
    if max_length is not None and isinstance(value, str) and len(value) > max_length:
        logger.warning(
            "row_mapper: field %r value %r is %d chars, exceeds maxLength=%d",
            field_name, value, len(value), max_length,
        )

    min_length = field_schema.get("minLength")
    if min_length is not None and isinstance(value, str) and len(value) < min_length:
        logger.warning(
            "row_mapper: field %r value %r is %d chars, below minLength=%d",
            field_name, value, len(value), min_length,
        )

    pattern = field_schema.get("pattern")
    if pattern and isinstance(value, str):
        try:
            if not re.search(pattern, value):
                logger.warning(
                    "row_mapper: field %r value %r does not match pattern %r",
                    field_name, value, pattern,
                )
        except re.error:
            # A pattern straight from third-party swagger.json may not be a
            # valid Python regex (e.g. .NET-specific syntax) — don't crash
            # the save over an unparseable constraint, just skip the check.
            pass

    minimum = field_schema.get("minimum")
    if minimum is not None and isinstance(value, (int, float)) and value < minimum:
        logger.warning(
            "row_mapper: field %r value %r is below minimum=%s",
            field_name, value, minimum,
        )

    maximum = field_schema.get("maximum")
    if maximum is not None and isinstance(value, (int, float)) and value > maximum:
        logger.warning(
            "row_mapper: field %r value %r exceeds maximum=%s",
            field_name, value, maximum,
        )


_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def _entity_prefixes(scalar_fields: dict) -> set[str]:
    """The screen prefixes APM puts in front of its field names (UOMName, UOMCreatedById -> 'uom'), normalised.

    APM schemas are prefixed per screen, so the audit field of the UOM screen is UOMCreatedById, not CreatedById. The
    prefixes are read from the first field (the record's own key, UOMId -> UOM) and kept only when a good share of the
    other fields start with them. The empty prefix (unprefixed names) always counts."""
    names = list(scalar_fields)
    prefixes = {""}
    if not names:
        return prefixes
    tokens = _CAMEL.findall(names[0])
    for k in range(1, len(tokens)):  # never the whole name
        prefix = column_limits.norm("".join(tokens[:k]))
        if not prefix:
            continue
        share = sum(1 for n in names if column_limits.norm(n).startswith(prefix)) / len(names)
        if share >= 0.4:
            prefixes.add(prefix)
    return prefixes


def _targets(scalar_fields: dict, wanted: dict) -> dict:
    """{schema field: value} for the system fields in `wanted` ({CreatedById: 7, ...}), matching both the plain name
    (CreatedById) and the screen-prefixed one (UOMCreatedById, LeaveSourceType)."""
    prefixes = _entity_prefixes(scalar_fields)
    out: dict = {}
    for field in scalar_fields:
        nf = column_limits.norm(field)
        for sys_name, value in wanted.items():
            ns = column_limits.norm(sys_name)
            if nf.endswith(ns) and nf[: len(nf) - len(ns)] in prefixes:
                out[field] = value
                break
    return out


def _fit_type(value, meta: dict):
    """A system value in the type the swagger gives its field (a numeric text for an integer field, text for a text one)."""
    ftype = (meta or {}).get("type")
    try:
        if ftype == "integer" and isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value)
        if ftype == "string" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    except (ValueError, TypeError):
        pass
    return value


def _fill_system_fields(body: dict, scalar_fields: dict, login: dict | None) -> list[str]:
    """
    Fills identity/audit/bookkeeping fields from the Login (see service.apm_session).
    Returns the names of the fields it filled so the response can say so.

      - identity/audit fields (CreatedById, TenantId, SourceType ...) always come from the login, whether the schema
        names them plainly (CreatedById) or with the screen prefix (UOMCreatedById, LeaveSourceType);
      - Version/Status/SortOrder get 0 only if the row had nothing;
      - the record's own primary key (first integer field named *Id) is 0 = "new record".
    """
    if login is None:
        return []
    from service.apm_session import system_values  # local import: keeps this module importable alone

    always, default_if_missing = system_values(login)
    filled: list[str] = []

    for name, value in _targets(scalar_fields, always).items():
        body[name] = _fit_type(value, scalar_fields.get(name))
        filled.append(name)

    for name, value in _targets(scalar_fields, default_if_missing).items():
        if _is_empty(body.get(name)):
            body[name] = _fit_type(value, scalar_fields.get(name))
            filled.append(name)

    # New record: the primary key is the first property and is an integer ending in "Id".
    for name, meta in scalar_fields.items():
        if (meta or {}).get("type") == "integer" and name.endswith("Id"):
            if name not in body and name not in filled:
                body[name] = 0
                filled.append(name)
        break

    return filled


async def map_row_to_schema(
    row: dict,
    scalar_fields: dict,
    screen_name: str,
    login: dict | None = None,
    option_codes: dict | None = None,
    learned_limits: dict | None = None,
    kms_limits: dict | None = None,
    learned_types: dict | None = None,
    learned_values: dict | None = None,
) -> dict:
    """
    Maps a generated/edited frontend row onto the real APM save schema.

    Returns:
      {
        "body": dict,                        # the actual save payload
        "missing_required_fields": list[str],# APM-required fields left empty/absent
        "unmatched_apm_fields": list[str],    # APM fields with no row match at all
        "unmatched_frontend_fields": list[str], # row keys never matched to an APM field
        "filled_from_login": list[str],
        "adjusted_fields": list[str],          # every value changed or added on the way out (said out loud, never silent)
        "unverified_fields": list[str],        # the part of adjusted_fields that satisfies a database rule but whose business
                                               #   meaning is NOT confirmed (values learned by probing)
        "from_row_fields": list[str],          # APM fields whose value came from the generated row
      }

    Learned knowledge (all keyed by normalised field name, see service/field_types.py and service/learned_values.py):
      learned_types  -- the REAL JSON type APM wants for a field (swagger said number, APM wants text): applied last.
      learned_values -- a value APM accepted for a field the row does not carry (a CHECK-constrained SourceType): sent for
                        fields the row did not supply, and reported as unverified.

    Size limits: before sending, every text value is fitted to the SMALLEST limit known for its field -- swagger
    maxLength, the KMS/PIE maxLength of the matching row field (kms_limits) and widths learned from earlier APM errors
    (learned_limits, keyed by normalised field name). See service/column_limits.py.

    Matching happens in two passes so exact matches always win regardless
    of field order:
      Pass 1 -- claim every EXACT name match, across ALL fields, first.
      Pass 2 -- fuzzy-match only fields that had no exact match, against
                whatever row keys are still unclaimed (see
                tools.apm_resolver_fuzzy.resolve_field_name, same
                string-similarity technique already used for
                module/endpoint resolution, ~75%+ confidence).
    Anything still unmatched on either side is reported (logged) rather
    than silently dropped.
    """
    body: dict = {}
    missing_required_fields: list[str] = []
    unmatched_apm_fields: list[str] = []
    adjusted_fields: list[str] = []
    unverified_fields: list[str] = []
    invalid_options: list[str] = []   # values the row holds that are not real options: the row is not sent
    learned_types = learned_types or {}
    learned_values = learned_values or {}
    learned_limits = learned_limits or {}
    kms_limits = kms_limits or {}

    # "needs_review" is a frontend-only bookkeeping key, never a real APM
    # field -- exclude it up front so it never counts as an unmatched
    # frontend field or gets fuzzy-matched against.
    remaining_row_keys = {k for k in row.keys() if k != "needs_review"}

    # Pass 1 -- claim every EXACT name match first, across ALL fields,
    # before any fuzzy matching happens. This has to be a separate pass:
    # if fuzzy-matching ran interleaved with exact-matching (one field at
    # a time, in whatever order scalar_fields happens to iterate in), an
    # earlier field with NO exact match could fuzzy-steal a row key that
    # was actually the perfect exact match for a field processed later
    # (e.g. an unrelated field like "SkillDomainCode" fuzzy-matching
    # against row key "DomainCode" before the real "DomainCode" schema
    # field gets its turn) -- silently breaking a save that used to work.
    field_matches: dict[str, str] = {}
    unresolved_fields: list[str] = []
    for field_name in scalar_fields:
        if field_name in row and field_name in remaining_row_keys:
            field_matches[field_name] = field_name
            remaining_row_keys.discard(field_name)
        else:
            unresolved_fields.append(field_name)

    # Pass 2 -- fuzzy-match only the fields that had no exact match, only
    # against row keys no exact match already claimed.
    for field_name in unresolved_fields:
        fuzzy_match = fuzzy.resolve_field_name(field_name, sorted(remaining_row_keys))
        if fuzzy_match is not None:
            matched_key, confidence = fuzzy_match
            # An integer "<Parent>Id" field must never be filled from a text value (a code or a name such as
            # "MANU-004"): that would be a guess. Such fields are filled with the parent's real APM id right before the
            # push (service/apm_lookup.py).
            meta = scalar_fields.get(field_name) or {}
            text_value = row.get(matched_key)
            if (
                meta.get("type") == "integer" and field_name.endswith("Id") and not meta.get("enum") and not meta.get("enum_labels")
                and isinstance(text_value, str) and text_value.strip() and not re.fullmatch(r"-?\d+", text_value.strip())
            ):
                continue
            logger.info(
                "row_mapper: fuzzy-matched APM field %r to frontend field %r (confidence=%.2f)",
                field_name, matched_key, confidence,
            )
            field_matches[field_name] = matched_key
            remaining_row_keys.discard(matched_key)

    for field_name, field_schema in scalar_fields.items():
        field_schema = field_schema or {}
        matched_key = field_matches.get(field_name)

        if matched_key is None:
            unmatched_apm_fields.append(field_name)
            if field_schema.get("is_required"):
                missing_required_fields.append(field_name)
            continue

        try:
            value = _coerce_value(field_name, row[matched_key], field_schema, (option_codes or {}).get(matched_key))
        except InvalidOption as e:
            invalid_options.append(f"{matched_key}: {e}")
            continue
        if active_flags.is_active_field(field_name):
            value = active_flags.coerce_for_schema(row[matched_key], field_schema, field_name)  # one format, in APM's own meaning of the flag

        # Fit to the smallest known size limit BEFORE sending, so a too-long value never reaches APM.
        known = [
            x for x in (
                field_schema.get("maxLength"),
                kms_limits.get(matched_key),
                learned_limits.get(column_limits.norm(field_name)),
            )
            if isinstance(x, int) and not isinstance(x, bool) and x > 0
        ]
        if known and isinstance(value, str):
            limit = min(known)
            fitted = column_limits.fit_value(field_name, value, limit)
            if fitted != value:
                adjusted_fields.append(f"{field_name}: '{value}' -> '{fitted}' (allowed {limit} characters)")
                value = fitted

        _validate_constraints(field_name, value, field_schema)

        if field_schema.get("is_required") and _is_empty(value):
            missing_required_fields.append(field_name)

        body[field_name] = value

    unmatched_frontend_fields = sorted(remaining_row_keys)

    # Fill the system fields from the Login, then stop reporting them as missing.
    filled_from_login = _fill_system_fields(body, scalar_fields, login)
    if filled_from_login:
        done = set(filled_from_login)
        unmatched_apm_fields = [f for f in unmatched_apm_fields if f not in done]
        missing_required_fields = [f for f in missing_required_fields if f not in done]

    # A screen with an active flag: its record Status is 1 ("live") unless the row carries a Status of its own. The generic
    # default of 0 (above) made APM list the pushed records as not live, so they were missing from its lookups.
    if any(active_flags.is_active_field(f) for f in scalar_fields):
        for name, value in _targets(scalar_fields, {"Status": 1}).items():
            if name not in field_matches:
                body[name] = _fit_type(value, scalar_fields.get(name))
                adjusted_fields.append(f"{name}: sent 1 (record is live; this screen has an active flag)")
                if name in unmatched_apm_fields:
                    unmatched_apm_fields.remove(name)

    from_row_fields = sorted(set(field_matches))

    # Values the database needed that the row does not carry, learned earlier by trying (CHECK / NOT NULL). Never over a
    # business value from the row; always reported as unverified.
    applied: set[str] = set()
    for field_name in scalar_fields:
        key = column_limits.norm(field_name)
        if key not in learned_values:
            continue
        if field_name in field_matches and not lv.is_system_like(field_name):
            continue
        body[field_name] = learned_values[key]
        applied.add(field_name)
        note = (
            f"{field_name}: sent {learned_values[key]!r} (unverified: the database needs a value here and APM accepted "
            f"this one earlier; its business meaning is not confirmed)"
        )
        adjusted_fields.append(note)
        unverified_fields.append(note)
    if applied:
        unmatched_apm_fields = [f for f in unmatched_apm_fields if f not in applied]
        missing_required_fields = [f for f in missing_required_fields if f not in applied]

    # Last of all: put every value into the type APM REALLY wants (learned from its own errors).
    for field_name, value in list(body.items()):
        wants = learned_types.get(column_limits.norm(field_name))
        if not wants or value is None or field_types.same_kind(value, wants):
            continue
        converted = field_types.coerce(value, wants)
        if type(converted) is not type(value) or converted != value:
            body[field_name] = converted
            adjusted_fields.append(f"{field_name}: {value!r} -> {converted!r} (APM wants {wants} here)")

    if missing_required_fields:
        logger.warning(
            "row_mapper: screen %r save is missing required APM fields: %s",
            screen_name, missing_required_fields,
        )
    if unmatched_apm_fields:
        logger.warning(
            "row_mapper: screen %r has APM fields with no matching row data: %s",
            screen_name, unmatched_apm_fields,
        )
    if unmatched_frontend_fields:
        logger.warning(
            "row_mapper: screen %r has row fields that didn't match any APM field: %s",
            screen_name, unmatched_frontend_fields,
        )

    return {
        "body": body,
        "missing_required_fields": missing_required_fields,
        "unmatched_apm_fields": unmatched_apm_fields,
        "unmatched_frontend_fields": unmatched_frontend_fields,
        "filled_from_login": filled_from_login,
        "adjusted_fields": adjusted_fields,
        "unverified_fields": unverified_fields,
        "invalid_options": invalid_options,
        "from_row_fields": from_row_fields,
    }