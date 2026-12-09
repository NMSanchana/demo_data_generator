import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from Agents import llm
from Agents.llm import get_model
from service import entity_assign, llm_cache, locale_rules

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_ROW_COUNT = 20
DEFAULT_EXISTING_SAMPLE_ROWS = 30        # rows of the existing data shown to the model when adding rows
DEFAULT_EXISTING_SAMPLE_MAX_CHARS = 12000  # and never more than this much JSON, however many fields a row has
DEFAULT_EXISTING_VALUES_IN_PROMPT = 200  # already-used identifier/name values listed per field (all are checked in code)


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def existing_sample_rows() -> int:
    """How many existing rows are sent to the model as context when adding rows (EXISTING_SAMPLE_ROWS)."""
    return _env_int("EXISTING_SAMPLE_ROWS", DEFAULT_EXISTING_SAMPLE_ROWS)


def _natural_key(value: str) -> list:
    """'INV-0010' sorts after 'INV-0009': digit runs compare as numbers."""
    import re
    return [(0, int(t)) if t.isdecimal() else (1, t.lower()) for t in re.split(r"(\d+)", str(value)) if t != ""]


def _fit_sample(rows: list[dict]) -> list[dict]:
    """Keep the prompt bounded: drop rows from the middle (the first and the latest ones matter most) until the
    sample fits EXISTING_SAMPLE_MAX_CHARS."""
    rows = list(rows)
    limit = _env_int("EXISTING_SAMPLE_MAX_CHARS", DEFAULT_EXISTING_SAMPLE_MAX_CHARS, minimum=500)
    while len(rows) > 2 and len(json.dumps(rows, default=str)) > limit:
        del rows[len(rows) // 2]
    return rows


def _cap_already_generated(already: dict) -> dict:
    """The values earlier batches of this run produced, as listed in the prompt. Every later batch used to be sent ALL of
    them, so a big screen paid for the same list again and again. Only the highest ones (naturally sorted, which is what a
    running sequence must continue after) are listed, up to ALREADY_GENERATED_IN_PROMPT per field; identifier_dedup still
    checks every value in code."""
    cap = _env_int("ALREADY_GENERATED_IN_PROMPT", 100)
    out: dict = {}
    for name, values in (already or {}).items():
        vals = list(values)
        out[name] = vals if len(vals) <= cap else sorted(vals, key=_natural_key)[-cap:]
    return out


def _used_values_for_prompt(existing_values: dict) -> dict:
    """{field: {"total": n, "latest": [...]}}: the highest (naturally sorted) values are the ones a new sequence must
    continue after. Only a bounded number is listed; the code that follows checks ALL of them."""
    cap = _env_int("EXISTING_VALUES_IN_PROMPT", DEFAULT_EXISTING_VALUES_IN_PROMPT)
    out: dict = {}
    for name, values in (existing_values or {}).items():
        vals = sorted({str(v) for v in values if v is not None}, key=_natural_key)
        if vals:
            out[name] = {"total": len(vals), "latest": vals[-cap:]}
    return out


def _load_prompt(filename: str) -> str:
    return (Path(__file__).resolve().parent.parent / "prompts" / filename).read_text(encoding="utf-8")


def _j(value) -> str:
    """Compact JSON for the prompt: no spaces after , and : (the model reads it the same, it costs fewer tokens)."""
    return json.dumps(value, default=str, separators=(",", ":"))


async def _ask_llm_json(system_prompt: str, user_message: str, temperature: float, stage: str | None = None) -> dict:
    # The step a call belongs to (for the token count): named by the caller, else taken from the agent module that asks.
    stage = stage or llm.stage_of_module(sys._getframe(1).f_globals.get("__name__"))
    try:
        response = await llm.chat(
            stage=stage,
            model=get_model(),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            temperature=temperature,
            response_format={"type": "json_object"},
        )
        choice = response.choices[0]
        text = choice.message.content or "{}"
        if getattr(choice, "finish_reason", None) == "length":
            # The reply hit the model's output limit and is cut off in the middle. Asking again with the same message would
            # be cut off at the same place, so the caller is told, and can ask for fewer rows instead.
            return {"error": "The model's reply was cut off (output limit reached).", "truncated": True}
        return json.loads(text)
    except Exception as e:
        logger.warning("DataGeneratorAgent LLM call failed: %s", e)
        return {"error": str(e)}


async def _ask_llm_json_cached(kind: str, system_prompt: str, user_message: str, temperature: float, stage: str | None = None, valid=None) -> dict:
    """_ask_llm_json, but a question already answered (same model, same prompt, same message) is answered from
    service/llm_cache.py instead of paying for the model again. `valid(result)` says whether an answer is worth remembering."""
    stage = stage or llm.stage_of_module(sys._getframe(1).f_globals.get("__name__"))
    key = llm_cache.make_key(kind, get_model(), system_prompt, user_message)
    hit = llm_cache.get(key)
    if hit is not None:
        logger.info("llm_cache: %s answered from the cache (no tokens used)", kind)
        return hit
    result = await _ask_llm_json(system_prompt, user_message, temperature, stage=stage)
    if "error" not in result and (valid is None or valid(result)):
        llm_cache.put(key, result)
    return result


async def build_entity_assignment_map(
    module: str,
    domain: str | None,
    subdomain: str | None,
    geography: str | None,
    picklist_field_names: list[str],
    dimension_brief: dict | None = None,
) -> dict[str, list[str]]:
    if not picklist_field_names:
        return {}

    system_prompt = _load_prompt("entity_assignment_prompt.txt")
    parts = [f"module: {module}"]
    if domain:
        parts.append(f"domain: {domain}")
    if subdomain:
        parts.append(f"subdomain: {subdomain}")
    if geography:
        parts.append(f"geography: {geography}")
    if dimension_brief:
        parts.append("dimension_brief (every dimension of the profile, already read; the values must fit it):")
        parts.append(_j(dimension_brief))
    parts.append("")
    parts.append("picklist_field_names:")
    parts.append(_j(picklist_field_names))
    user_message = "\n".join(parts)

    # The same module, settings and dropdown fields give the same shared value lists as last time (also keeps the names the same
    # from run to run).
    result = await _ask_llm_json_cached(
        "entity_pools", system_prompt, user_message, temperature=0.7, stage="Entity pools",
        valid=lambda r: isinstance(r.get("pools"), dict) and any(isinstance(v, list) and v for v in r["pools"].values()),
    )
    if "error" in result:
        logger.warning("build_entity_assignment_map: LLM call failed, screens will generate independently: %s", result["error"])
        return {}

    pools = result.get("pools") or {}
    return {k: v for k, v in pools.items() if isinstance(v, list) and v}


def _locale_block(state: dict, fields: list[dict]) -> list[str]:
    """The currency / language / country rules for this screen (empty when the profile and screen have none)."""
    rules = state.get("profile_rules") or {}
    found = locale_rules.locale_fields(fields)
    row_money, base_money = locale_rules.money_fields(fields, state.get("apm_type_hints"))
    spec = (state.get("option_plan") or {}).get("currency")
    base = rules.get("currency")

    block: dict = {}
    if base:
        block["profile_currency"] = base
    if rules.get("languages"):
        block["profile_languages"] = rules["languages"]
    if rules.get("country"):
        block["profile_country"] = rules["country"]
    if rules.get("name_style"):
        block["name_style"] = rules["name_style"]
    if rules.get("tax_ids"):
        block["tax_ids"] = rules["tax_ids"]
    for tag, items in found.items():
        block[f"{tag}_fields"] = [f["field_name"] for f in items]
    if row_money or base_money:
        block["money_fields"] = row_money + base_money
        if spec and spec.get("money"):
            block["amounts_written_in"] = base
            block["amount_rule"] = (
                f"Write EVERY money field of EVERY row as a {base} amount, even when the row's currency is different. The "
                "system converts it to the row's currency afterwards, so never convert it yourself. Do not write amounts "
                "inside text fields."
            )
        elif "currency" in found:
            block["amount_rule"] = "Size every money field for the row's own currency."
        elif base:
            block["amounts_written_in"] = base
            block["amount_rule"] = f"This screen has no currency dropdown: every money field is a {base} amount."
    if not block:
        return []
    return ["", "locale_rules (currency, language and country of this screen; follow them exactly):", _j(block)]


def _build_user_message(state: dict) -> str:
    row_count = state.get("row_count") or DEFAULT_ROW_COUNT
    fields = state.get("generated_fields") or []

    parts = [
        f"module: {state['module']}",
        f"screen: {state['screen']}",
    ]

    if state.get("domain"):
        parts.append(f"domain: {state['domain']}")

    if state.get("subdomain"):
        parts.append(f"subdomain: {state['subdomain']}")

    if state.get("geography"):
        parts.append(f"geography: {state['geography']}")
        parts.append(
            "geography_already_resolved: "
            + ("true" if state.get("geography_already_resolved") else "false")
        )

    brief = state.get("dimension_brief")
    if brief:
        parts.append("")
        parts.append(
            "dimension_brief (the profile's dimensions, read for you before generation. EVERY dimension listed here "
            "shapes the data of this screen, none is optional. Follow shared_facts exactly, and where two dimensions "
            "disagree follow the winner named in conflicts):"
        )
        parts.append(_j(brief))

    parts.extend(_locale_block(state, fields))

    apm_type_hints = state.get("apm_type_hints") or {}
    if apm_type_hints:
        parts.append("")
        parts.append(
            "apm_field_types (the REAL save-target type for these field names -- "
            "generate a value of exactly this type, not display text, for any "
            "field listed here. Each entry may also carry: is_required (true "
            "means APM will reject the save if this field is left blank -- "
            "never leave it empty); and value-shape constraints APM enforces "
            "-- maxLength/minLength (character count), pattern (a regex the "
            "value must match), minimum/maximum (numeric range). Respect all "
            "of these when generating a value for a field that has them):"
        )
        parts.append(_j(apm_type_hints))

        parent_values = state.get("parent_values") or {}
        fk_options_block = {
            field_name: field_meta["fk_options"]
            for field_name, field_meta in apm_type_hints.items()
            if field_meta.get("fk_options") and field_name not in parent_values  # parent values take priority
        }
        if fk_options_block:
            parts.append("")
            parts.append(
                "apm_fk_options (for these fields, you MUST pick one of the "
                "real id values listed here, matched to whichever option "
                "best fits the row's context -- never invent a new id):"
            )
            parts.append(_j(fk_options_block))

    parent_values = state.get("parent_values") or {}
    if parent_values:
        parts.append("")
        parts.append(
            "parent_values (each of these fields points at a row of ANOTHER screen that was generated "
            "earlier in this same run. For every field listed, the value MUST be copied exactly from its "
            "list -- never invent one, never alter it. Spread the rows across the listed values so several "
            "parent records are used, and let the rest of the row make sense with the chosen parent):"
        )
        parts.append(_j(parent_values))

    entity_assignment_map = state.get("entity_assignment_map") or {}
    relevant_pools = {
        f["field_name"]: entity_assignment_map[f["field_name"]]
        for f in fields
        if f.get("kind") == "picklist" and f["field_name"] in entity_assignment_map
        and f["field_name"] not in parent_values  # a parent's values win over the shared pool
        and not (f.get("options") or f.get("allowed_values"))  # a field with real options never uses an invented pool
    }
    if relevant_pools:
        parts.append("")
        parts.append(
            "preferred_picklist_values (use ONLY these values for the matching "
            "field, so the same named entities appear consistently across every "
            "screen in this request):"
        )
        parts.append(_j(relevant_pools))

    existing_rows = state.get("existing_rows") or []
    if existing_rows:
        parts.append("")
        parts.append(
            f"existing_rows (this screen ALREADY has {state.get('existing_total') or len(existing_rows)} stored row(s) in its "
            f"current version v{state.get('existing_version')}; below is a sample of them, the first and the latest. You are "
            "ADDING new rows after them, not replacing them. Write the new rows so they belong to the same dataset: follow "
            "the rules in the instructions for adding to existing data):"
        )
        parts.append(_j(_fit_sample(existing_rows)))

    # Unique keys already used: stored rows when adding, and (in every mode, a new version included) everything that
    # earlier generations and pushes already took. Keys that are taken are rejected by the target system.
    used = _used_values_for_prompt(state.get("existing_values") or {})
    if used:
        parts.append("")
        parts.append(
            "used_values (identifier / unique-key values that were ALREADY generated or stored for this screen. Never "
            "reuse any of them, in any letter case. \"latest\" lists the highest ones: continue numbering and code "
            "sequences after them, keeping the same prefix, separator and number of digits):"
        )
        parts.append(_j(used))

    self_parents = state.get("self_parent_fields") or {}
    if self_parents:
        parts.append("")
        parts.append(
            "self_parent_fields (these fields point at ANOTHER row of this same screen, a hierarchy. Write an empty string "
            "for them: they are linked to earlier rows after generation):"
        )
        parts.append(_j(sorted(self_parents)))

    parts.append("")
    parts.append("fields:")
    parts.append(_j(_prompt_fields(fields, state.get("option_plan"), state.get("entity_fields"))))

    # From here on the message differs from batch to batch of the same screen. Everything above is the same for all of them, so
    # OpenAI's prompt cache serves it at half price instead of billing it again.
    parts.append("")
    parts.append(f"row_count: {row_count}")

    row_total = state.get("row_total") or 0
    if row_total > row_count:
        first = (state.get("row_offset") or 0) + 1
        parts.append("")
        parts.append(
            f"row_position (this reply holds rows {first} to {first + row_count - 1} of {row_total} for this screen. Other replies "
            "for the other rows are written at the same time, so when a code or number is a running sequence, row k of the whole "
            "screen gets the k-th number of the sequence (continuing after used_values when listed). Never restart at 1 in a later "
            "reply. Names, codes and other unique values must differ from every other row of the screen):"
        )
        parts.append(_j({"first_row": first, "last_row": first + row_count - 1, "total_rows": row_total}))

    already = _cap_already_generated(state.get("already_generated") or {})
    if already:
        parts.append("")
        parts.append(
            "already_generated (an earlier batch of this same request already produced "
            "these values. Do NOT repeat any of them, and continue identifier numbering "
            "after them):"
        )
        parts.append(_j(already))

    if state.get("regenerating"):
        parts.append("")
        parts.append(
            "regenerating: true (an earlier attempt at these rows did not carry the assigned values. Follow assigned_options "
            "exactly this time)."
        )

    assigned = state.get("assigned_options") or []
    if any(assigned):
        parts.append("")
        parts.append(
            "assigned_options (the Option Planner decided which real option or parent value every row carries, so that every "
            "option and every combination appears. Row k of THIS reply MUST carry exactly the listed value in each listed "
            "field, written exactly as given (a number stays a number, true/false stay booleans). Never replace it with another "
            "value. Write every other field so the whole row makes sense with these values):"
        )
        parts.append(_j([{"row": k + 1, "values": a} for k, a in enumerate(assigned)]))

    entities = state.get("assigned_entities") or []
    if any(entities):
        parts.append("")
        parts.append(
            "assigned_entities (these fields refer to the SAME real entities on every screen of the demo: one connected "
            "universe of employees, customers, branches and so on. Row k of THIS reply MUST carry exactly the listed values "
            "in the listed fields, written exactly as given, so the same code always goes with the same name, department, "
            "email and so on. Never change, shorten or replace one. Write every other field so the row makes sense for that "
            "entity: a row for a Finance employee gets finance-style details, an amount fits a customer's size):"
        )
        parts.append(_j([{"row": k + 1, "values": e} for k, e in enumerate(entities)]))

    seeds = state.get("row_seeds") or []
    if any(seeds):
        parts.append("")
        parts.append(
            "row_seeds (this screen is a fixed master set. Row k of THIS reply is exactly the record listed: put its code, "
            "name and symbol in the matching fields, and fill the other fields so they fit that record):"
        )
        parts.append(_j([{"row": k + 1, **(sd or {})} for k, sd in enumerate(seeds)]))

    return "\n".join(parts)


def _prompt_fields(fields: list[dict], plan: dict | None, entity_fields: list[str] | None = None) -> list[dict]:
    """The field records as the model sees them. The option lists of fields that have an assignment are left out: the
    assigned value is the only one the model may use, and a list of 131 options or 125 years per call is only noise.
    Fields that refer to the connected universe get their value only from assigned_entities."""
    assigned = set((plan or {}).get("required") or {})
    from_universe = set(entity_fields or [])
    out = []
    for f in fields:
        # "selector" (a CSS hook of the screen) and empty values mean nothing to the model; False and 0 do, so they stay
        g = {k: v for k, v in f.items() if k not in ("options", "selector", "source_tag") and v not in (None, "", [], {})}
        if f["field_name"] in assigned:
            g.pop("allowed_values", None)
            g["value_comes_from"] = "assigned_options"
        elif f["field_name"] in from_universe:
            g["value_comes_from"] = "assigned_entities"
        out.append(g)
    return out


def _concurrency() -> int:
    """Batches written at the same time for ONE screen (GENERATION_CONCURRENCY, default 4). 1 = one after another."""
    return _env_int("GENERATION_CONCURRENCY", 4)


# Rows asked for in ONE model call. A reply that is too long is cut off by the model's output limit (broken JSON, paid for and
# useless), and the longer the reply the more the model loses track of each row's assigned values. So a call asks for at most
# MAX_ROWS_PER_CALL rows, fewer when the screen has many fields (a row of 40 fields is much longer than a row of 8).
MAX_ROWS_PER_CALL = 50
MIN_ROWS_PER_CALL = 5
OUTPUT_TOKEN_BUDGET = 10000      # of the ~16k output tokens the model allows, a reply is planned to use at most this many
TOKENS_PER_FIELD = 12            # a short value with its key, quotes and separators


def _field_tokens(f: dict) -> int:
    """Rough output tokens one value of this field takes in a row."""
    ml = f.get("max_length")
    if isinstance(ml, int) and not isinstance(ml, bool) and ml > 60:
        return min(60, TOKENS_PER_FIELD + ml // 8)      # a long text field (description, address) takes more room
    return TOKENS_PER_FIELD


def _rows_per_call(fields: list[dict] | None = None) -> int:
    """Rows asked for in ONE LLM call: as many as fit safely in the model's output, never more than MAX_ROWS_PER_CALL."""
    per_row = sum(_field_tokens(f) for f in (fields or [])) or TOKENS_PER_FIELD * 10
    return max(MIN_ROWS_PER_CALL, min(MAX_ROWS_PER_CALL, OUTPUT_TOKEN_BUDGET // per_row))


def calls_needed(total: int, fields: list[dict] | None = None) -> int:
    """How many model calls `total` rows take (the retries and the review rounds are not counted)."""
    per_call = _rows_per_call(fields)
    return -(-max(0, total) // per_call)


def _half_state(state: dict, start: int, want: int) -> dict:
    """The batch state for rows [start, start+want) of a batch (used to split a cut-off batch, or to top up a short one)."""
    st = dict(state)
    for key in ("assigned_options", "row_seeds", "assigned_entities"):
        st[key] = (state.get(key) or [])[start:start + want]
    st["row_count"] = want
    st["row_offset"] = (state.get("row_offset") or 0) + start
    return st


async def _one_batch(system_prompt: str, batch_state: dict, fields: list[dict] | None = None) -> dict:
    """One LLM call for one batch.
    - A reply that was cut off (output limit) is not asked again as it is: the batch is split in two and each half is asked
      for, so the tokens are not spent twice on the same cut-off reply.
    - Any other failed call is tried once more before the batch counts as failed."""
    message = _build_user_message(batch_state)
    result = await _ask_llm_json(system_prompt, message, temperature=0.8, stage="Row generation")
    if result.get("truncated"):
        want = int(batch_state.get("row_count") or 0)
        if want < 2:
            return result
        half = want // 2
        logger.warning("generate_rows: a batch of %d row(s) was cut off by the output limit; asking for %d + %d instead", want, half, want - half)
        first = await _one_batch(system_prompt, _half_state(batch_state, 0, half), fields)
        if "error" in first:
            return first
        first_rows = [r for r in (first.get("rows") or []) if isinstance(r, dict)]
        second_state = _half_state(batch_state, half, want - half)
        id_like = [f["field_name"] for f in (fields or []) if f.get("kind") in ("identifier", "name")]
        if first_rows and id_like:
            seen = dict(second_state.get("already_generated") or {})
            for n in id_like:
                vals = [str(r[n]) for r in first_rows if r.get(n) is not None]
                if vals:
                    seen[n] = list(seen.get(n) or []) + vals
            second_state["already_generated"] = seen
        second = await _one_batch(system_prompt, second_state, fields)
        rows = first_rows + ([r for r in (second.get("rows") or []) if isinstance(r, dict)] if "error" not in second else [])
        out = {"rows": rows}
        if first.get("resolved_geography"):
            out["resolved_geography"] = first["resolved_geography"]
        return out
    if "error" in result:
        logger.warning("generate_rows: batch failed (%s), trying once more", result["error"])
        result = await _ask_llm_json(system_prompt, message, temperature=0.8, stage="Row generation")
    return result


async def generate_rows(
    state: dict,
    total: int,
    assignments: list[dict] | None = None,
    seeds: list[dict | None] | None = None,
    other_rows: list[dict] | None = None,
    entities: list[dict] | None = None,
) -> tuple[list[dict], list[int], str | None, str | None]:
    """Generate `total` rows in batches of ROWS_PER_LLM_CALL, several batches at a time (GENERATION_CONCURRENCY).

    The first batch runs alone: it resolves the typed place and sets the style of the identifiers. The rest run in waves.
    Every wave is shown all identifiers the earlier waves produced; batches of the same wave are told their row position
    so numbered codes do not clash, and identifier_dedup (the safety net after generation) renames any that still do.
    A wave is read in order; at the first short or failed batch the rest of that wave is dropped and the next wave starts
    from the rows really made, so row k always carries assignment k.

    assignments[k] / seeds[k] / entities[k] belong to row k of this call (the option values, master record and connected
    entity values that row must carry).
    other_rows are rows of the same screen that already exist elsewhere (when only some rows are redone), so identifiers
    are not repeated. Returns (rows, rows per batch, resolved geography, error). `error` is only set when no row at all
    could be produced; a later failing batch just ends the loop with the rows already made."""
    fields = state.get("generated_fields") or []
    per_call = _rows_per_call(fields)
    system_prompt = _load_prompt("data_generator_prompt.txt")
    id_like = [f["field_name"] for f in fields if f.get("kind") in ("identifier", "name")]
    assignments = assignments or []
    seeds = seeds or []
    entities = entities or []

    rows: list[dict] = []
    batches: list[int] = []
    resolved_geography = None
    base_state = dict(state)
    base_state.pop("assigned_options", None)
    base_state.pop("row_seeds", None)
    base_state.pop("assigned_entities", None)

    def make_state(start: int, want: int) -> dict:
        st = dict(base_state)
        st["row_count"] = want
        st["assigned_options"] = assignments[start:start + want]
        st["row_seeds"] = seeds[start:start + want]
        st["assigned_entities"] = entities[start:start + want]
        st["row_offset"] = start
        st["row_total"] = total
        known = list(other_rows or []) + rows
        if known:
            seen = {n: [str(r[n]) for r in known if r.get(n) is not None] for n in id_like}
            st["already_generated"] = {n: v for n, v in seen.items() if v}
        return st

    while len(rows) < total:
        first_batch = not rows and not batches
        n_batches = 1 if first_batch else min(_concurrency(), -(-(total - len(rows)) // per_call))
        plans: list[tuple[int, int]] = []
        pos = len(rows)
        for _ in range(n_batches):
            want = min(per_call, total - pos)
            if want <= 0:
                break
            plans.append((pos, want))
            pos += want
        states = [make_state(st, w) for st, w in plans]
        if resolved_geography is not None:
            for st in states:
                st["geography"] = resolved_geography
                st["geography_already_resolved"] = True

        results = await asyncio.gather(*[_one_batch(system_prompt, st, fields) for st in states])

        stopped = False
        for (start, want), result in zip(plans, results):
            if "error" in result:
                if rows:
                    logger.warning("generate_rows: a batch failed (%s) -- keeping the %d row(s) already generated", result["error"], len(rows))
                    stopped = True
                    break
                return [], batches, None, result["error"]
            batch = [r for r in (result.get("rows") or []) if isinstance(r, dict)][:want]
            if not batch:
                if rows:
                    stopped = True
                    break
                return [], batches, None, "Agent returned no rows."
            rows.extend(batch)
            batches.append(len(batch))
            logger.info("generate_rows: batch of %d done (%d/%d rows)", len(batch), len(rows), total)

            # The first batch resolves the typed place; later batches reuse it unchanged.
            if state.get("geography") and resolved_geography is None:
                resolved_geography = result.get("resolved_geography") or state["geography"]
            if len(batch) < want:
                # Short batch: the rows after it no longer line up with their assignments, so the batches of this wave that
                # come after it would be thrown away (and their tokens wasted). Ask once for just the missing rows; when
                # they arrive the next batch of the wave still lines up and is kept.
                missing = want - len(batch)
                top = make_state(start + len(batch), missing)
                if resolved_geography is not None:
                    top["geography"] = resolved_geography
                    top["geography_already_resolved"] = True
                top_result = await _one_batch(system_prompt, top, fields)
                extra = [r for r in (top_result.get("rows") or []) if isinstance(r, dict)][:missing] if "error" not in top_result else []
                if extra:
                    rows.extend(extra)
                    batches.append(len(extra))
                    logger.info("generate_rows: topped up %d missing row(s) (%d/%d rows)", len(extra), len(rows), total)
                if len(extra) < missing:
                    break

        if stopped:
            break                       # (a short batch just ends the wave early: the next wave starts from the rows really made)

    return rows, batches, resolved_geography, None


async def data_generator_agent_node(state: dict) -> dict:
    fields = state.get("generated_fields") or []
    if not fields:
        return {
            "generated_rows": [],
            "resolved_geography": None,
            "generation_error": "No fields available — schema extraction must run first.",
            "generation_batches": [],
        }

    logger.info(
        "data_generator_agent_node: generating for module=%r screen=%r "
        "domain=%s subdomain=%s geography=%s apm_ready=%s",
        state.get("module"), state.get("screen"),
        bool(state.get("domain")), bool(state.get("subdomain")), bool(state.get("geography")),
        bool(state.get("apm_type_hints")),
    )

    total = state.get("row_count") or DEFAULT_ROW_COUNT  # already raised by the Option Planner when more rows were needed
    plan = state.get("option_plan") or {}
    entities = _entity_assignments(state, total)
    rows, batches, resolved_geography, error = await generate_rows(
        state, total, assignments=plan.get("assignments"), seeds=plan.get("seeds"), entities=entities,
    )
    if error:
        return {"generated_rows": [], "resolved_geography": None, "generation_error": error, "generation_batches": batches}

    logger.info("data_generator_agent_node: generated %d row(s)", len(rows))
    return {
        "generated_rows": rows, "resolved_geography": resolved_geography, "generation_error": None, "generation_batches": batches,
        "entity_assignments": entities,
    }


def _entity_assignments(state: dict, total: int) -> list[dict]:
    """Which connected-universe record each row carries ([] when the screen refers to no shared entity)."""
    bindings = state.get("entity_bindings") or []
    if not bindings:
        return []
    master = state.get("entity_master") or {}
    return entity_assign.assign_rows(
        bindings, state.get("entity_pool") or {}, total,
        master=master.get("type"), skip_keys=master.get("skip_keys") or (), seed=f"{state.get('module')}|{state.get('screen')}",
    )


async def regenerate_rows(state: dict, indexes: list[int]) -> list[dict]:
    """Make the rows at `indexes` again (the Option Reviewer found them not following their assignment). Only those rows
    are generated; the rows that were fine are shown to the model as already used, so identifiers stay unique."""
    plan = state.get("option_plan") or {}
    rows = state.get("generated_rows") or []
    assignments = [(plan.get("assignments") or [{}] * len(rows))[i] for i in indexes]
    seeds = [((plan.get("seeds") or [None] * len(rows))[i]) for i in indexes]
    keep = [r for i, r in enumerate(rows) if i not in set(indexes)]
    redo_state = dict(state)
    redo_state["regenerating"] = True
    entities = state.get("entity_assignments") or []
    redo_entities = [entities[i] if i < len(entities) else {} for i in indexes] if entities else []
    with llm.stage("Regenerate flagged rows"):
        new_rows, _, _, error = await generate_rows(
            redo_state, len(indexes), assignments=assignments, seeds=seeds, other_rows=keep, entities=redo_entities,
        )
    if error:
        logger.warning("regenerate_rows: could not redo %d row(s): %s", len(indexes), error)
        return []
    return new_rows