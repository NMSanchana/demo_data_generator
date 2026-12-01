import asyncio
import json
import logging
import time
from pathlib import Path

from dotenv import load_dotenv

from Agents.llm import get_client, get_model

from localedata.apm_modules import APM_MODULES
from service import apm_screen_map
from service.apm_client import get_swagger_spec
from tools import apm_resolver_fuzzy as fuzzy

load_dotenv()

logger = logging.getLogger(__name__)

MODULE_LLM_FALLBACK_THRESHOLD = 0.75
ENDPOINT_LLM_FALLBACK_THRESHOLD = 0.7

# --- cross-module search tuning -------------------------------------------------------------------------------
STRONG_NAME_SCORE = 0.85        # name match this good (and fields agree) is accepted without looking further
MIN_FIELD_OVERLAP = 0.4         # when field names are known, a "strong" match must also share this much of them
PRIMARY_MIN_NAME = 0.45         # same floor the resolver always used inside the KMS module
OTHER_MODULE_MIN_NAME = 0.7     # stricter outside the KMS module: a wrong match there is worse than none
OTHER_MODULE_MIN_OVERLAP = 0.3  # when field names are known, an other-module candidate must share this much
KMS_MODULE_BONUS = 0.03         # ties go to the module the KMS named
SEARCH_CONCURRENCY = 8          # swagger downloads in flight at once
FAILURE_CACHE_SECONDS = 60      # a failed resolution is only remembered briefly (never "forever")
FRAMEWORK_FIRST = ("Framework", "Hubs")  # where screens most often live when they are not in the KMS module

# Per-process cache of SUCCESSFUL resolutions (the permanent memory is the ddpa_apm_screen_map table). Failures are
# kept only for FAILURE_CACHE_SECONDS, so a network blip or a newly published endpoint never sticks.
_resolution_cache: dict[str, dict] = {}
_failure_cache: dict[str, tuple[float, dict]] = {}
_locks: dict[str, asyncio.Lock] = {}


def _load_prompt() -> str:
    return (Path(__file__).resolve().parent.parent / "prompts" / "apm_resolver_prompt.txt").read_text(encoding="utf-8")


async def _ask_llm(user_message: str) -> dict:
    client = get_client()
    try:
        response = await client.chat.completions.create(
            model=get_model(),
            messages=[
                {"role": "system", "content": _load_prompt()},
                {"role": "user", "content": user_message},
            ],
            temperature=0,
            response_format={"type": "json_object"},
        )
        text = response.choices[0].message.content or "{}"
        return json.loads(text)
    except Exception as e:
        logger.warning("ApmResolverAgent LLM call failed: %s", e)
        return {"error": str(e)}


async def _llm_resolve_module(query: str) -> dict:
    candidates = [{"module": m["module"], "path": m["path"]} for m in APM_MODULES]
    return await _ask_llm(f"scope: module\nquery: {query}\n\ncandidates:\n{json.dumps(candidates)}")


async def _llm_resolve_endpoint(spec: dict, query: str) -> dict:
    candidates = [
        {"entity": entity, "path": path}
        for path, _op_id, entity, schema_name in fuzzy.iter_save_operations(spec)
        if schema_name
    ]
    return await _ask_llm(f"scope: endpoint\nquery: {query}\n\ncandidates:\n{json.dumps(candidates)}")


# ---------------------------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------------------------

def _combined(c: dict, has_hints: bool) -> float:
    """Single ranking number. Name match decides; when the screen's field names are known the overlap with the
    endpoint's schema counts too, so 'the same screen name in two modules' is settled by which schema really fits."""
    base = c["name_score"] * 0.6 + c["overlap"] * 0.4 if has_hints else c["name_score"]
    return base + (KMS_MODULE_BONUS if c.get("primary") else 0.0)


def _is_strong(c: dict, has_hints: bool) -> bool:
    return c["name_score"] >= STRONG_NAME_SCORE and (not has_hints or c["overlap"] >= MIN_FIELD_OVERLAP)


def _candidate(entry_module: str, entry_path: str, spec: dict, ranked: dict, primary: bool, via: str) -> dict:
    return {**ranked, "module": entry_module, "path_prefix": entry_path, "spec": spec, "primary": primary, "via": via}


async def _build_result(c: dict, matched_by: str) -> dict:
    field_info = await fuzzy.extract_schema_fields(c["spec"], c["schema_name"])
    return {
        "ok": True,
        "module": c["module"],
        "path_prefix": c["path_prefix"],
        "entity": c["entity"],
        "endpoint_path": c["path"],
        "schema_name": c["schema_name"],
        "scalar_fields": field_info["scalar_fields"],
        "nested_fields": field_info["nested_fields"],
        "resolved_via": matched_by,
    }


async def _remember(module_query: str, screen_query: str, c: dict, matched_by: str) -> None:
    await apm_screen_map.save(
        module_query, screen_query,
        apm_module=c["module"], path_prefix=c["path_prefix"], entity=c["entity"],
        endpoint_path=c["path"], schema_name=c["schema_name"],
        confidence=max(c["name_score"], 0.0), matched_by=matched_by,
    )


async def _try_stored(module_query: str, screen_query: str) -> dict | None:
    """Use the remembered mapping IF it is still true. Returns a finished resolution, or None to search again.
    Only a confirmed 'endpoint is gone' deletes the memory; a swagger that merely could not be reached is not
    treated as proof, so a temporary APM outage never wipes good mappings."""
    stored = await apm_screen_map.get(module_query, screen_query)
    if not stored:
        return None

    entry = {"module": stored["apm_module"], "path": stored["path_prefix"]}
    try:
        spec = await get_swagger_spec(entry["path"], entry["module"])
        op = next((o for o in fuzzy.iter_save_operations(spec) if o[0] == stored["endpoint_path"] and o[3]), None)
        if op is None:  # the cached spec may be a few minutes old: confirm against a fresh one before giving up
            spec = await get_swagger_spec(entry["path"], entry["module"], force_refresh=True)
            op = next((o for o in fuzzy.iter_save_operations(spec) if o[0] == stored["endpoint_path"] and o[3]), None)
    except Exception as e:  # noqa: BLE001
        logger.warning("apm resolver: stored mapping for %s/%s could not be verified (%s); searching instead", module_query, screen_query, e)
        return None

    if op is None:
        logger.info("apm resolver: stored endpoint %s in %s no longer exists; forgetting it and searching again", stored["endpoint_path"], entry["module"])
        await apm_screen_map.delete(module_query, screen_query)
        return None

    path, _op_id, entity, schema_name = op
    c = {"module": entry["module"], "path_prefix": entry["path"], "spec": spec, "path": path,
         "entity": entity, "schema_name": schema_name, "name_score": float(stored.get("confidence") or 1.0), "overlap": 0.0}
    await apm_screen_map.touch(module_query, screen_query)
    logger.info("apm resolver: %s/%s -> %s %s (stored mapping)", module_query, screen_query, entry["module"], path)
    return await _build_result(c, "stored")


async def _resolve_kms_module(module_query: str) -> "fuzzy.ResolvedModule | None":
    module_match = fuzzy.resolve_module(module_query)
    if module_match is None or module_match.confidence < MODULE_LLM_FALLBACK_THRESHOLD:
        agent_result = await _llm_resolve_module(module_query)
        if "error" not in agent_result:
            entry = next((m for m in APM_MODULES if m["module"] == agent_result.get("module")), None)
            if entry:
                module_match = fuzzy.ResolvedModule(
                    module=entry["module"], path=entry["path"], cluster=entry["cluster"],
                    confidence=float(agent_result.get("confidence", 0.6)),
                )
    return module_match


async def _primary_candidates(module_match, queries: list[str], screen_query: str, hints: list[str]) -> tuple[list[dict], str | None]:
    """Candidates from the module the KMS named. Returns (candidates, error_text_if_swagger_unavailable)."""
    try:
        spec = await get_swagger_spec(module_match.path, module_match.module)
    except Exception as e:  # noqa: BLE001
        return [], f"Could not fetch APM schema for module '{module_match.module}': {e}"

    ranked = fuzzy.rank_save_endpoints(spec, queries, hints, min_name=PRIMARY_MIN_NAME)
    cands = [_candidate(module_match.module, module_match.path, spec, r, True, "kms_module") for r in ranked]

    if not cands or cands[0]["name_score"] < ENDPOINT_LLM_FALLBACK_THRESHOLD:
        agent_result = await _llm_resolve_endpoint(spec, screen_query)
        if "error" not in agent_result:
            for path, op_id, entity, schema_name in fuzzy.iter_save_operations(spec):
                if path == agent_result.get("path") and entity == agent_result.get("entity") and schema_name:
                    conf = float(agent_result.get("confidence", 0.6))
                    overlap = fuzzy.field_overlap(hints, fuzzy.schema_property_names(spec, schema_name))
                    llm_pick = {"path": path, "operation_id": op_id, "entity": entity, "schema_name": schema_name,
                                "name_score": round(max(conf, ENDPOINT_LLM_FALLBACK_THRESHOLD), 3), "overlap": overlap}
                    cands = [c for c in cands if c["path"] != path]
                    cands.insert(0, _candidate(module_match.module, module_match.path, spec, llm_pick, True, "kms_module"))
                    break
    return cands, None


def _search_tiers(primary_module: str | None, primary_cluster: str | None) -> list[list[dict]]:
    """Modules to search after the KMS module, most likely first: Framework/Hubs, then the same cluster, then the rest."""
    rest = [m for m in APM_MODULES if m["module"] != primary_module]
    tier1 = [m for m in rest if m["module"] in FRAMEWORK_FIRST]
    seen = {m["module"] for m in tier1}
    tier2 = [m for m in rest if m["module"] not in seen and primary_cluster and m["cluster"] == primary_cluster]
    seen |= {m["module"] for m in tier2}
    tier3 = [m for m in rest if m["module"] not in seen]
    return [t for t in (tier1, tier2, tier3) if t]


async def _search_other_modules(
    primary_module: str | None, primary_cluster: str | None, queries: list[str], hints: list[str],
) -> tuple[list[dict], int, int]:
    """Look for the screen's Save endpoint in every OTHER module, tier by tier, stopping once a strong match is
    found. Returns (candidates, modules_searched, modules_unreachable)."""
    has_hints = bool(hints)
    sem = asyncio.Semaphore(SEARCH_CONCURRENCY)
    found: list[dict] = []
    searched = unreachable = 0

    async def fetch(entry: dict):
        async with sem:
            try:
                return entry, await get_swagger_spec(entry["path"], entry["module"])
            except Exception as e:  # noqa: BLE001  (a module without a swagger just can't be a candidate)
                logger.debug("apm resolver search: no swagger for %s: %s", entry["module"], e)
                return entry, None

    for tier in _search_tiers(primary_module, primary_cluster):
        for entry, spec in await asyncio.gather(*(fetch(e) for e in tier)):
            if spec is None:
                unreachable += 1
                continue
            searched += 1
            for r in fuzzy.rank_save_endpoints(spec, queries, hints, min_name=OTHER_MODULE_MIN_NAME):
                if has_hints and r["overlap"] < OTHER_MODULE_MIN_OVERLAP:
                    continue
                found.append(_candidate(entry["module"], entry["path"], spec, r, False, "search"))
        if any(_is_strong(c, has_hints) for c in found):
            break
    return found, searched, unreachable


# ---------------------------------------------------------------------------------------------------------------
# main resolution
# ---------------------------------------------------------------------------------------------------------------

async def _resolve_uncached(
    module_query: str, screen_query: str, screen_aliases: list[str] | None = None,
    field_hints: list[str] | None = None, use_stored: bool = True,
) -> dict:
    queries = [screen_query, *(screen_aliases or [])]
    hints = list(dict.fromkeys(h for h in (field_hints or []) if h))
    has_hints = bool(hints)

    # 1) remembered answer (validated against the live swagger)
    if use_stored:
        stored = await _try_stored(module_query, screen_query)
        if stored:
            return stored

    # 2) the module the KMS named -- right ~90% of the time
    module_match = await _resolve_kms_module(module_query)
    primary_cands: list[dict] = []
    primary_error: str | None = None
    if module_match is not None:
        primary_cands, primary_error = await _primary_candidates(module_match, queries, screen_query, hints)
        if primary_cands and _is_strong(primary_cands[0], has_hints):
            best = primary_cands[0]
            await _remember(module_query, screen_query, best, "kms_module")
            return await _build_result(best, "kms_module")

    # 3) not (convincingly) there: search every other module, most likely first
    found, searched, unreachable = await _search_other_modules(
        module_match.module if module_match else None, module_match.cluster if module_match else None, queries, hints,
    )

    pool = primary_cands + found
    if pool:
        best = max(pool, key=lambda c: _combined(c, has_hints))
        matched_by = "kms_module" if best.get("primary") else "search"
        if not best.get("primary"):
            logger.info(
                "apm resolver: %s/%s not found under KMS module %s; found in %s (%s, name=%.2f overlap=%.2f)",
                module_query, screen_query, module_match.module if module_match else "?", best["module"],
                best["path"], best["name_score"], best["overlap"],
            )
        await _remember(module_query, screen_query, best, matched_by)
        return await _build_result(best, matched_by)

    # 4) nowhere
    where = f"module '{module_match.module}'" if module_match else f"module '{module_query}'"
    if module_match is None and not searched:
        return {"ok": False, "error": f"Could not resolve module '{module_query}' against the APM module manifest."}
    if primary_error and not searched:
        return {"ok": False, "error": primary_error}
    note = f" ({unreachable} module(s) had no reachable schema)" if unreachable else ""
    return {
        "ok": False,
        "error": f"Could not resolve screen '{screen_query}' to a Save endpoint under {where} or any of the other {searched} APM modules searched{note}.",
    }


async def resolve_apm_schema(
    module_query: str, screen_query: str, force_refresh: bool = False,
    screen_aliases: list[str] | None = None, field_hints: list[str] | None = None,
) -> dict:
    """
    Resolve module_query/screen_query to a real APM Save endpoint + its request schema.

    Order: remembered mapping (verified) -> the KMS module -> search all other modules (Framework/Hubs first) ->
    remember the winner. If the same screen name exists in several modules, the best name + schema-field match
    wins (field_hints = the screen's field names, from the KMS schema or from a generated row).

    Returns {"ok": True, "module", "path_prefix", "entity", "endpoint_path", "schema_name", "scalar_fields",
    "nested_fields", "resolved_via"} on success, or {"ok": False, "error": str} on failure -- generation still
    proceeds on failure (see steps/apm_schema_resolution.py), only Save is disabled.
    """
    cache_key = f"{module_query}|{screen_query}"
    if not force_refresh:
        if cache_key in _resolution_cache:
            return _resolution_cache[cache_key]
        failed = _failure_cache.get(cache_key)
        if failed and time.time() - failed[0] < FAILURE_CACHE_SECONDS:
            return failed[1]

    lock = _locks.setdefault(cache_key, asyncio.Lock())
    async with lock:  # two requests for the same screen share one search
        if not force_refresh:
            if cache_key in _resolution_cache:
                return _resolution_cache[cache_key]
        result = await _resolve_uncached(
            module_query, screen_query, screen_aliases, field_hints, use_stored=not force_refresh,
        )

    if result.get("ok"):
        _resolution_cache[cache_key] = result
        _failure_cache.pop(cache_key, None)
    else:
        _failure_cache[cache_key] = (time.time(), result)
    return result