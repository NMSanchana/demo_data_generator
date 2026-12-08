"""Entity universe agent.

Writes the records of ONE kind of entity (employees, customers, branches ...) for the connected universe: believable,
distinct, fictional records that fit the profile's domain, geography, language and size. It is called by
service/entity_registry.py, once per kind that the screens of a run refer to and that the profile does not have yet
(and again when a master screen needs more records than exist).

The model writes names and facts only. Keys (EMP-0001 ...) are made in code (entity_types.make_key), so they are always
unique and fit their field's size limit; a related fact (an employee's department) is checked in code to be one of the
real records, and a name that is repeated or too long is dropped or cut here. If the model fails, plain names
("Employee 7") fill the gap so a run never stops because of it.
"""

import asyncio
import json
import logging
import os

from Agents.data_generator_agent import _ask_llm_json, _load_prompt
from service import entity_types as et

logger = logging.getLogger(__name__)

BATCH = 20                  # records asked for in one call
NAMES_SHOWN = 150           # already used names listed to the model per call
RELATED_SHOWN = 40          # related names listed per kind


def _concurrency() -> int:
    try:
        return max(1, int(os.getenv("UNIVERSE_CONCURRENCY", "4")))
    except ValueError:
        return 4


def _cut(name: str, limit: int | None) -> str:
    name = " ".join(str(name).split())
    if limit and len(name) > limit:
        cut = name[:limit].rstrip()
        space = cut.rfind(" ")
        name = cut[:space].rstrip() if space >= limit // 2 else cut
    return name


def _clean(raw: dict, entity_type: str, related: dict[str, list[str]], name_limit: int | None, taken: set[str], index: int) -> dict | None:
    """One model record -> {"name", "attrs"}, or None when it is unusable (no name, already used)."""
    if not isinstance(raw, dict):
        return None
    name = _cut(raw.get("name") or "", name_limit)
    if not name or name.casefold() in taken:
        return None
    allowed = et.ENTITY_TYPES[entity_type]["attrs"]
    attrs: dict = {}
    for k, v in (raw.get("attrs") or {}).items() if isinstance(raw.get("attrs"), dict) else []:
        if k in allowed and v not in (None, "") and not isinstance(v, (dict, list)):
            attrs[k] = str(v).strip()
    for rel in allowed:
        if rel in et.RELATION_ATTRS:
            names = related.get(rel) or []
            if not names:
                attrs.pop(rel, None)
                continue
            exact = {n.casefold(): n for n in names}
            attrs[rel] = exact.get(str(attrs.get(rel, "")).casefold()) or names[index % len(names)]
    return {"name": name, "attrs": attrs}


async def build_entities(
    entity_type: str,
    count: int,
    *,
    context: dict,
    related_names: dict[str, list[str]] | None = None,
    existing_names: list[str] | None = None,
    name_limit: int | None = None,
) -> list[dict]:
    """Up to `count` new records [{"name", "attrs"}] (fewer when the model cannot produce enough distinct ones)."""
    definition = et.ENTITY_TYPES[entity_type]
    related = {k: (v or []) for k, v in (related_names or {}).items()}
    taken = {n.casefold() for n in (existing_names or [])}
    system_prompt = _load_prompt("entity_universe_prompt.txt")
    made: list[dict] = []
    stalled = 0

    while len(made) < count and stalled < 3:
        remaining = count - len(made)
        sizes = []
        left = remaining
        for _ in range(_concurrency()):
            if left <= 0:
                break
            sizes.append(min(BATCH, left))
            left -= sizes[-1]
        used_now = sorted(taken)[-NAMES_SHOWN:]
        payloads = [
            {
                "entity_type": entity_type,
                "what_it_is": definition["describe"],
                "count": n,
                "context": context,
                "attributes": definition["attrs"],
                "related_names": {k: v[:RELATED_SHOWN] for k, v in related.items() if k in definition["attrs"]},
                "already_used_names": used_now,
                **({"max_name_length": name_limit} if name_limit else {}),
            }
            for n in sizes
        ]
        results = await asyncio.gather(*[_ask_llm_json(system_prompt, json.dumps(p, default=str), temperature=0.9) for p in payloads])
        before = len(made)
        for want, result in zip(sizes, results):
            if "error" in result:
                logger.warning("entity_universe: %s batch failed: %s", entity_type, result["error"])
                continue
            for raw in (result.get("entities") or [])[:want]:
                rec = _clean(raw, entity_type, related, name_limit, taken, len(made))
                if rec:
                    made.append(rec)
                    taken.add(rec["name"].casefold())
        stalled = stalled + 1 if len(made) == before else 0
    return made[:count]


def plain_entities(entity_type: str, count: int, first_number: int, related_names: dict[str, list[str]] | None = None, name_limit: int | None = None) -> list[dict]:
    """The fallback when the model produced too few records: plain, distinct names ('Employee 7'), related facts still real."""
    related = related_names or {}
    out = []
    for i in range(count):
        attrs = {}
        for rel in et.ENTITY_TYPES[entity_type]["attrs"]:
            names = related.get(rel) or []
            if rel in et.RELATION_ATTRS and names:
                attrs[rel] = names[(first_number + i) % len(names)]
        out.append({"name": _cut(f"{et.label(entity_type)} {first_number + i}", name_limit), "attrs": attrs})
    return out