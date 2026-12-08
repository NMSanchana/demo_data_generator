"""
The connected universe of a profile: ONE set of named entities (company, branches, departments, employees, customers,
vendors, items, banks) that every screen of every module draws from, so "Meera Iyer, EMP-0007, Finance" is the same
person on every screen she appears on, in this run and in every later run or "add rows".

  - prepare_universe() runs once per Generate. It looks at which entities the selected screens refer to (field names, see
    service/entity_types.py), loads what the profile already has, and writes the missing kinds with the entity universe
    agent. Volumes follow the size dimension (Small / Medium / Large).
  - Records are stored in the profile's own database (dd_entities) so the next run and "add rows" reuse them. If the
    profile database is not ready the universe still works for this run, it just is not kept.
  - A master screen (Employee Master) needs as many records as it has rows; Universe.ensure() grows the universe on demand.
  - A universe built for other settings (a different geography or domain) is rebuilt only while the profile holds no
    generated data; otherwise it is kept, so what is already stored stays consistent with it.

Nothing here raises into the run: every failure ends as "this run goes without the universe" with a log line.
"""

import hashlib
import json
import logging

from Agents import entity_universe_agent
from service import entity_types as et
from service import relationship_planner, run_store

logger = logging.getLogger(__name__)


def _basis(domain, subdomain, geography, dimensions: list[dict]) -> str:
    """Identifies the settings a universe was written for."""
    payload = [domain or "", subdomain or "", geography or "", sorted((d.get("name", ""), d.get("value", "")) for d in dimensions or [])]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


class Universe:
    def __init__(self, profile_id: str, basis: str, context: dict, factor: float, limits: dict[str, dict], log=None) -> None:
        self.profile_id = profile_id
        self.basis = basis
        self.context = context
        self.factor = factor
        self.limits = limits                  # {type: {"key": int | None, "name": int | None}} from the bound fields
        self.log = log
        self.records: dict[str, list[dict]] = {}
        self.core: dict[str, int] = {}        # how many records other screens spread their rows over
        self.persist = True

    # ---- reading ----------------------------------------------------------

    def pool(self, entity_type: str, full: bool = False) -> list[dict]:
        recs = self.records.get(entity_type) or []
        return recs if full else recs[: self.core.get(entity_type, len(recs))]

    def pools_for(self, bindings: list[dict], master: str | None) -> dict[str, list[dict]]:
        """The records a screen may use: its bound kinds and the kinds those point at. A master screen sees every record
        of its own kind (it needs one per row), everything else only the core of the universe."""
        types: set[str] = set()
        for g in bindings:
            types.add(g["type"])
            types.update(et.related_types(g["type"]))
        return {t: self.pool(t, full=(t == master)) for t in types if self.records.get(t)}

    def summary(self) -> str:
        return ", ".join(et.count_text(t, len(self.records[t])) for t in et.BUILD_ORDER if self.records.get(t))

    # ---- growing ----------------------------------------------------------

    def _note(self, message: str) -> None:
        if self.log is not None:
            self.log.info(message)

    async def _write(self, entity_type: str, count: int, first_seq: int) -> list[dict]:
        """`count` new records of a kind, numbered from first_seq (keys and fitted names included). Never raises."""
        lim = self.limits.get(entity_type) or {}
        related = {rt: [r["name"] for r in self.pool(rt)] for rt in et.related_types(entity_type)}
        existing = [r["name"] for r in self.records.get(entity_type, [])]
        made: list[dict] = []
        try:
            made = await entity_universe_agent.build_entities(
                entity_type, count, context=self.context, related_names=related, existing_names=existing, name_limit=lim.get("name"),
            )
        except Exception:  # noqa: BLE001
            logger.exception("entity_registry: the model could not write the %s records", entity_type)
        if len(made) < count:
            if self.log is not None:
                self.log.warning(f"Only {len(made)} of {count} {et.label(entity_type).lower()} record(s) could be written by the model; plain names fill the rest.")
            made += entity_universe_agent.plain_entities(
                entity_type, count - len(made), first_seq + len(made), related, lim.get("name"),
            )
        return [
            {"seq": first_seq + i, "key": et.make_key(entity_type, first_seq + i, lim.get("key")), "name": r["name"], "attrs": r.get("attrs") or {}}
            for i, r in enumerate(made)
        ]

    async def ensure(self, entity_type: str, needed: int) -> None:
        """Make sure at least `needed` records of a kind exist (a master screen needs one per row)."""
        have = len(self.records.get(entity_type) or [])
        needed = min(needed, et.max_per_type() * 4)
        if have >= needed or entity_type not in et.ENTITY_TYPES:
            return
        new = await self._write(entity_type, needed - have, have + 1)
        self.records.setdefault(entity_type, []).extend(new)
        await _insert(self.profile_id, entity_type, new, self.basis, self)
        self._note(f"The {et.label(entity_type).lower()} list grew from {have} to {len(self.records[entity_type])} record(s) because a screen needs one per row.")


# ----------------------------------------------------------------------
# Storage (profile database, table dd_entities)
# ----------------------------------------------------------------------

async def _db(profile_id: str):
    try:
        return await run_store._profile_pool(profile_id)
    except Exception:  # noqa: BLE001
        logger.exception("entity_registry: could not open the profile database of %s", profile_id)
        return None


async def _load(profile_id: str) -> dict[str, dict]:
    """{type: {"basis", "records": [...]}} as stored. {} when nothing is stored or the database is not available."""
    pool = await _db(profile_id)
    if pool is None:
        return {}
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT entity_type, seq, entity_key, name, attrs, basis FROM dd_entities ORDER BY entity_type, seq")
    except Exception:  # noqa: BLE001
        logger.exception("entity_registry: could not read the stored universe of %s", profile_id)
        return {}
    out: dict[str, dict] = {}
    for r in rows:
        slot = out.setdefault(r["entity_type"], {"basis": r["basis"], "records": []})
        attrs = r["attrs"] if isinstance(r["attrs"], dict) else json.loads(r["attrs"] or "{}")
        slot["records"].append({"seq": r["seq"], "key": r["entity_key"], "name": r["name"], "attrs": attrs})
    return out


async def _insert(profile_id: str, entity_type: str, records: list[dict], basis: str, universe: "Universe | None" = None) -> None:
    if not records or (universe is not None and not universe.persist):
        return
    pool = await _db(profile_id)
    if pool is None:
        if universe is not None:
            universe.persist = False
        return
    try:
        async with pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO dd_entities (entity_type, seq, entity_key, name, attrs, basis) VALUES ($1, $2, $3, $4, $5, $6) "
                "ON CONFLICT (entity_type, entity_key) DO NOTHING",
                [(entity_type, r["seq"], r["key"], r["name"], r["attrs"], basis) for r in records],
            )
    except Exception:  # noqa: BLE001
        logger.exception("entity_registry: could not store the %s records of %s", entity_type, profile_id)
        if universe is not None:
            universe.persist = False


async def _delete_type(profile_id: str, entity_type: str) -> None:
    pool = await _db(profile_id)
    if pool is None:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM dd_entities WHERE entity_type = $1", entity_type)
    except Exception:  # noqa: BLE001
        logger.exception("entity_registry: could not clear the stored %s records of %s", entity_type, profile_id)


# ----------------------------------------------------------------------
# One run
# ----------------------------------------------------------------------

def _field_limits(fields: list[dict], group: dict) -> tuple[int | None, int | None]:
    by_name = {f.get("field_name"): f for f in fields}

    def of(name):
        ml = (by_name.get(name) or {}).get("max_length")
        return ml if isinstance(ml, int) and not isinstance(ml, bool) and ml > 0 else None

    return of(group.get("key_field")), of(group.get("name_field"))


async def prepare_universe(
    profile_id: str,
    screens: list[tuple[str, list[dict]]],
    *,
    domain: str | None,
    subdomain: str | None,
    geography: str | None,
    dimensions: list[dict],
    dimension_brief: dict | None,
    has_stored_data: bool,
    log,
) -> Universe | None:
    """The universe for this run, or None when no selected screen refers to a shared entity.
    screens = [(screen name, its fields)] of every screen that will be generated."""
    needed: set[str] = set()
    limits: dict[str, dict] = {}
    for name, fields in screens:
        master = relationship_planner.entity_master(name, fields)
        for g in relationship_planner.entity_bindings(fields, name, master=master):
            needed.add(g["type"])
            needed.update(et.related_types(g["type"]))
            kl, nl = _field_limits(fields, g)
            slot = limits.setdefault(g["type"], {"key": None, "name": None})
            for k, v in (("key", kl), ("name", nl)):
                if v and (slot[k] is None or v < slot[k]):
                    slot[k] = v
    if not needed:
        return None

    context = {"domain": domain, "subdomain": subdomain, "geography": geography, "dimension_brief": dimension_brief}
    basis = _basis(domain, subdomain, geography, dimensions)
    factor = et.size_factor(dimensions)
    uni = Universe(profile_id, basis, context, factor, limits, log)
    stored = await _load(profile_id)

    reused: list[str] = []
    built: list[str] = []
    for t in [t for t in et.BUILD_ORDER if t in needed]:
        slot = stored.get(t)
        target = et.target_count(t, factor)
        if slot and slot["records"]:
            if slot["basis"] != basis and not has_stored_data:
                log.info(f"The {et.label(t).lower()} list was written for other profile settings; it is written again.")
                await _delete_type(profile_id, t)
                slot = None
            elif slot["basis"] != basis:
                log.info(f"The {et.label(t).lower()} list was written for earlier profile settings and is kept, because this profile already holds generated data that uses it. Delete the profile's data to write it again.")
        if slot and slot["records"]:
            uni.records[t] = slot["records"]
            uni.core[t] = min(len(slot["records"]), target)
            reused.append(t)
            continue
        recs = await uni._write(t, target, 1)
        uni.records[t] = recs
        uni.core[t] = len(recs)
        await _insert(profile_id, t, recs, basis, uni)
        built.append(t)

    parts = []
    if built:
        parts.append("written now: " + ", ".join(et.count_text(t, len(uni.records[t])) for t in built))
    if reused:
        parts.append("reused from earlier runs: " + ", ".join(et.count_text(t, len(uni.records[t])) for t in reused))
    log.info("Connected universe (the same names on every screen): " + "; ".join(parts) + ".")
    if not uni.persist:
        log.warning("The universe could not be stored in the profile database, so it is used for this run only.")
    return uni