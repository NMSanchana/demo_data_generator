import asyncio
import copy
import logging
import os
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

from models import (
    GenerateRequest,
    ActiveJobResponse,
    GenerateStartResponse,
    JobStatusResponse,
    PlanNotice,
    PlanRequest,
    PlanResponse,
    PlannedScreen,
    ResolvedFeature,
    ScreenResult,
    SaveRowRequest,
    SaveRowResponse,
    StorageInfo,
    VerifyRowsRequest,
    VerifyRowsResponse,
)
from workflow.graph import generator_graph
from service.apm_client import execute_save
from service.apm_session import login_warnings
from service import apm_auth, apm_targets, profiles_service
from service import feature_resolver, relationship_planner, option_plan, volume_planner
from service import consistency_check, entity_assign, entity_registry, locale_rules
from service.postgres_client import init_pool, close_pool
from service import profile_db, run_store, kms_catalog, job_store, stats_service, key_history, column_limits, unique_fields
from service import apm_errors, field_types, learned_values
from service import active_flags, apm_lookup, row_verifier
from service.push_fixer import PushFixer
from service.run_log import RunLog, plain_error
from Agents import architecture_agent
from Agents import llm as llm_usage
from service import token_usage
from Agents.apm_resolver_agent import resolve_apm_schema
from Agents.data_generator_agent import build_entity_assignment_map, calls_needed, existing_sample_rows
from Agents.dimension_brief_agent import build_dimension_brief
from steps import schema_extraction
from tools.schema_parser import classify_fields
from steps.apm_schema_resolution import resolve_for_generation
from tools.row_mapper import map_row_to_schema
from localedata.domain import DOMAIN_LIST
from localedata import apm_modules
from service.table_setup import run_migrations
from routers import profiles, dimensions, dashboard, kms, audit, apm, assistant

load_dotenv()

# --- Generation-only controls (all optional, set in .env) -------------------
# APM_ENABLED=false  -> skip every APM / swagger / foreign-key lookup. Generation
#                       then needs only KMS (or GitLab) + OpenAI. Push-to-APM is off.
# MAX_FIELDS_PER_SCREEN -> some KMS screens hold hundreds of fields. Only the first N
#                       (mandatory fields first) are generated. 0 = no cap. When a screen is
#                       capped, the response says so (fields_total / fields_capped) and the
#                       Generator page shows a notice.
APM_ENABLED = os.getenv("APM_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
try:
    MAX_FIELDS_PER_SCREEN = int(os.getenv("MAX_FIELDS_PER_SCREEN", "0"))
except ValueError:
    MAX_FIELDS_PER_SCREEN = 0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Demo Data Generator",
    description=(
        "Generates realistic, domain- and geography-aware demo data for any "
        "module/screen in the product, for use in sales demos. Every field "
        "value comes from an LLM call — nothing is templated or randomly "
        "assembled. Preview is always available; pushing reviewed rows into "
        "the real APM system is an explicit, per-row, opt-in action."
    ),
    version="3.0.0",
)

# Only the frontend's own address may call this API. Set CORS_ORIGINS in .env (comma separated) for any other.
CORS_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "CORS_ORIGINS",
        "http://localhost:8080,http://127.0.0.1:8080,http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# Register store routers
app.include_router(profiles.router)
app.include_router(dimensions.router)
app.include_router(dashboard.router)
app.include_router(kms.router)
app.include_router(audit.router)
app.include_router(apm.router)  # APM targets + push sessions (/apm/...)
app.include_router(assistant.router)


async def _startup_backfill() -> None:
    try:
        await profile_db.backfill_profile_dbs()
        await stats_service.backfill_summaries()
    except Exception:  # noqa: BLE001 -- never let a background task die noisily
        logger.exception("startup backfill failed")


@app.on_event("startup")
async def on_startup():
    await init_pool()
    await run_migrations()
    # In the background, so startup is not held up: give every profile a database, upgrade the existing ones to the
    # per-screen-version schema, then fill the Dashboard's summary tables from them.
    app.state.backfill_task = asyncio.create_task(_startup_backfill())


@app.on_event("shutdown")
async def on_shutdown():
    await profile_db.close_all_pools()
    await close_pool()


@app.get("/health")
async def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------
# Metadata endpoints backing the frontend's selectors
# ---------------------------------------------------------------------

@app.get("/meta/domains", summary="Full worldwide Domain list backing the searchable Domain dropdown (quick-pick only -- any typed value is also accepted)")
def get_domains() -> dict:
    return {"domains": DOMAIN_LIST}


@app.get("/meta/apm", summary="Whether pushing is switched on and how many APM targets are saved (rows go to the target chosen at push time)")
async def get_apm_info() -> dict:
    try:
        host = apm_modules._apm_api_host()
    except RuntimeError:
        host = None  # APM_DOC_HOST / APM_API_HOST not set in .env
    try:
        target_count = await apm_targets.count_targets()
    except Exception:  # noqa: BLE001 -- the status line must never fail because the targets table is unreadable
        logger.exception("could not count the APM targets")
        target_count = 0
    return {"enabled": APM_ENABLED, "host": host, "target_count": target_count}


# ---------------------------------------------------------------------
# Generate
# ---------------------------------------------------------------------

async def _resolve_feature_screens(features: list) -> list[dict]:
    """
    For each requested feature, for EACH of its data_templates: resolve
    that dataTemplate to a real {module, screen} (service.feature_resolver).

    If the match came from KMS AND that KMS record carries a fields list,
    use it directly (via classify_fields_from_names) and skip
    architecture_agent/schema_extraction entirely for that screen -- KMS's
    fields are used as PRIMARY when available, per the agreed direction.
    Otherwise (manual_mapping match, or a KMS match with no fields data)
    fall back to the original flow: architecture_agent resolves the real
    component file, schema_extraction parses its actual HTML.

    One feature can therefore produce several results, one per
    data_template, and different data_templates within the same feature
    can take different paths (one from KMS fields, another via real source
    parsing) independently.
    """
    out: list[dict] = []
    for feat in features:
        for data_template in feat.data_templates:
            mapping = await feature_resolver.resolve_feature_screen(data_template)
            if not mapping.get("ok"):
                out.append({
                    "ok": False, "feature": feat, "data_template": data_template,
                    "screen_name": data_template,
                    "error": mapping["error"],
                })
                continue

            module, apm_module, screen = mapping["module"], mapping["apm_module"], mapping["screen"]
            screen_id = mapping.get("screen_id")
            kms_fields = mapping.get("kms_fields")

            if kms_fields:
                out.append({
                    "ok": True, "feature": feat, "data_template": data_template,
                    "module": module, "apm_module": apm_module, "screen_id": screen_id, "screen_name": screen,
                    "resolved_via": mapping["resolved_via"],
                    "fields_source": "kms",
                    "path": None,
                    "fields": classify_fields(kms_fields),
                })
                continue

            # GitLab is only the fallback for screens KMS has no fields for. If it is unreachable or
            # misconfigured, that ONE screen fails with a clear message -- not the whole request (500).
            try:
                resolved = await architecture_agent.resolve_screen(module, screen)
            except Exception as e:
                logger.warning("feature_resolver: GitLab fallback failed for %r (%s)", screen, e)
                out.append({
                    "ok": False, "feature": feat, "data_template": data_template, "screen_name": screen,
                    "error": (
                        f"KMS has no field data for '{screen}' (screen id {screen_id}), and the GitLab fallback failed: {e}. "
                        "Check SOURCE_GITLAB_TOKEN, SOURCE_GITLAB_PROJECT_ID and SOURCE_GITLAB_BRANCH in .env."
                    ),
                })
                continue
            if not resolved.get("ok"):
                out.append({"ok": False, "feature": feat, "data_template": data_template, "screen_name": screen, "error": resolved.get("error", "Resolution failed")})
                continue

            out.append({**resolved, "ok": True, "feature": feat, "data_template": data_template, "module": module, "apm_module": apm_module, "screen_id": screen_id, "resolved_via": mapping["resolved_via"], "fields_source": "architecture_agent"})
    return out


async def _build_contexts(resolved: list[dict], *, connected: bool = False) -> list[dict]:
    # Schema extraction (cached, deterministic) + APM schema resolution (cached) for every
    # successfully resolved feature/screen.
    screen_contexts: list[dict] = []
    for r in resolved:
        feat = r["feature"]
        if not r.get("ok"):
            screen_contexts.append({
                "ok": False, "feature": feat, "data_template": r["data_template"], "screen_name": r["screen_name"], "error": r["error"],
            })
            continue

        if r["fields_source"] == "kms":
            fields = r["fields"]  # already classified in _resolve_feature_screens
        else:
            fields = schema_extraction.extract_fields(r["path"], r["component_html"])

        if not fields:
            screen_contexts.append({"ok": False, "feature": feat, "data_template": r["data_template"], "screen_name": r["screen_name"], "error": "No form fields found on this screen."})
            continue

        fields_total = len(fields)
        fields_capped = MAX_FIELDS_PER_SCREEN > 0 and fields_total > MAX_FIELDS_PER_SCREEN
        if fields_capped:
            logger.info(
                "generate: %s has %d fields -- using the first %d (MAX_FIELDS_PER_SCREEN)",
                r["screen_name"], len(fields), MAX_FIELDS_PER_SCREEN,
            )
            fields = fields[:MAX_FIELDS_PER_SCREEN]

        # APM gets the APM-side module name and, as alternates for matching the Save endpoint,
        # the KMS screen id's tail (e.g. "ACCOUNTS_MACCOUNT" -> "MACCOUNT") besides the display name.
        sid = r.get("screen_id") or ""
        aliases = [sid.split("_", 1)[1]] if "_" in sid else ([sid] if sid else [])
        if connected:
            # The connected runner resolves exact CSV routes against the session's
            # OpenAPI host. Do not consult the global/test-database resolver here.
            apm_resolution = {"ok": False, "error": "Target contract check pending"}
        elif APM_ENABLED:
            field_hints = [f["field_name"] for f in fields if f.get("field_name")]  # lets the resolver pick the right module by schema
            apm_resolution = await resolve_for_generation(r["apm_module"], r["screen_name"], aliases, field_hints)
        else:
            apm_resolution = {"ok": False, "error": "APM is switched off (APM_ENABLED=false) -- preview only."}

        screen_contexts.append({
            "ok": True,
            "feature": feat,
            "data_template": r["data_template"],
            "module": r["module"],
            "apm_module": r["apm_module"],
            "screen_id": r.get("screen_id"),
            "screen_name": r["screen_name"],
            "resolved_path": r.get("path"),
            "resolved_via": r["resolved_via"],
            "fields_source": r["fields_source"],
            "fields": fields,
            "fields_total": fields_total,
            "fields_capped": fields_capped,
            "apm_resolution": apm_resolution,
        })
    return screen_contexts


def _up(v) -> str:
    return str(v or "").strip().upper()


async def _plan_relationships(request: GenerateRequest, screen_contexts: list[dict]) -> dict:
    """
    Phase 1b. Works out how the selected screens relate (service/relationship_planner.py):
      - parents that are missing from the run are resolved and added (unless auto_add_parents is off);
      - parents that already have data in the profile's current version are reused instead (always, when available);
      - the screens are ordered parents first.
    Never fails the request: on any problem the screens simply run in the order given, as before.
    """
    info = {"contexts": screen_contexts, "plan": None, "stored": {}, "stored_rows": {}}
    try:
        ok_ids = [c["screen_id"] for c in screen_contexts if c["ok"] and c.get("screen_id")]
        if not ok_ids:
            return info
        stored_info = await run_store.stored_screen_info(request.profile.id)
        stored = {sid: v["version_no"] for sid, v in stored_info.items()}
        stored_rows = {sid: v["row_count"] for sid, v in stored_info.items()}
        plan = await relationship_planner.build_plan(ok_ids, auto_add=request.auto_add_parents, stored=stored)

        # resolve and add the missing parent screens
        if plan["auto_add"]:
            needed_by: dict[str, list[str]] = {}
            for l in plan["links"]:
                if l["status"] in ("auto_added",) and l["parent"] in plan["auto_add"]:
                    needed_by.setdefault(l["parent"], []).append(plan["names"].get(l["child"], l["child"]))
            parent_rows = volume_planner.parent_rows(request.row_count)   # was min(rows, 20); now PARENT_ROWS_CAP (default 50)
            extra = [
                ResolvedFeature(id=sid, name=plan["names"].get(sid, sid), data_templates=[sid], row_count=parent_rows)
                for sid in plan["auto_add"]
            ]
            new_contexts = await _build_contexts(await _resolve_feature_screens(extra))
            for c in new_contexts:
                c["auto_added"] = True
                c["auto_added_for"] = sorted(set(needed_by.get(_up(c.get("screen_id")), [])))
            screen_contexts = screen_contexts + new_contexts
            logger.info("generate: added %d parent screen(s) first: %s", len(new_contexts),
                        ", ".join(plan["names"].get(s, s) for s in plan["auto_add"]))

        # parents first (screens without a screen id, i.e. failed ones, keep their place at the end)
        position = {sid: i for i, sid in enumerate(plan["order"])}
        screen_contexts = sorted(screen_contexts, key=lambda c: position.get(_up(c.get("screen_id")), len(position)))
        info.update({"contexts": screen_contexts, "plan": plan, "stored": stored, "stored_rows": stored_rows})
    except Exception:  # noqa: BLE001
        logger.exception("generate: relationship planning failed -- generating screens independently")
    return info


# Most rows of an already-stored parent screen that are loaded to link child screens to. The parent's rows are
# only read: they are not copied or stored again (versions are per screen).
MAX_REUSED_ROWS = 1000


_STOPPED = object()


async def _cancellable(job: "job_store.Job", coro):
    """Await `coro`, but give up AT ONCE when the person presses Stop (job.cancel_event): the work in progress is cancelled
    and _STOPPED is returned. Anything else behaves like a plain await (result returned, exception raised)."""
    task = asyncio.ensure_future(coro)
    waiter = asyncio.ensure_future(job.cancel_event.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        task.cancel()
        waiter.cancel()
        raise
    if task in done:
        waiter.cancel()
        return task.result()
    task.cancel()
    try:
        await task
    except BaseException:  # noqa: BLE001 - the cancelled work ends with CancelledError; nothing else matters now
        pass
    return _STOPPED


class JobFailed(Exception):
    """The run cannot continue; the message is shown on the page."""


def _error_result(ctx: dict, message: str) -> ScreenResult:
    feat = ctx["feature"]
    return ScreenResult(
        status="error", message=message,
        feature_id=feat.id, feature_name=feat.name, data_template=ctx["data_template"],
        screen=ctx["screen_name"], screen_id=ctx.get("screen_id"),
        auto_added=bool(ctx.get("auto_added")), auto_added_for=ctx.get("auto_added_for") or [],
    )


def _reused_result(screen_id: str, data: dict) -> ScreenResult:
    """A parent screen that was not generated: its rows come from that screen's current stored version."""
    version = data.get("version_no")
    rows = data.get("rows") or []
    return ScreenResult(
        status="ok", message=f"Reused from v{version}",
        feature_id=data.get("feature_id"), feature_name=data.get("feature_name") or data.get("name"),
        data_template=data.get("data_template"), resolved_via=data.get("resolved_via"), fields_source=data.get("fields_source"),
        screen=data.get("name") or screen_id, module=data.get("module"), kms_module=data.get("kms_module"),
        screen_id=data.get("screen_id") or screen_id,
        fields=data.get("fields") or [], rows=rows, row_count=len(rows),
        apm_ready=bool(data.get("apm_ready")),
        reused=True, reused_from_version=version,
        relationship_notes=[f"Reused from v{version} ({len(rows)} row(s) already in your database); not generated again."],
    )


async def _existing_context(request: GenerateRequest, ctx: dict) -> dict:
    """What the generator must know about data that already exists for this screen.

    1. "Add rows" mode: the sample of the screen's existing rows and every identifier/name value already used, so the
       generator continues from them (existing_rows, existing_total, existing_version, existing_values).
    2. EVERY mode (including a new version): the unique-key (identifier) values that were already generated or pushed
       for this screen in earlier versions and earlier generations. They are returned as existing_values too, so the
       generator is told not to reuse them and the dedup step renumbers any that slip through.
    {} when there is nothing to report. Never raises."""
    out: dict = {}
    screen_name = ctx.get("screen_name")
    if request.profile.mode == "add":
        try:
            key = profile_db.screen_key(ctx.get("screen_id"), screen_name)
            sample = await run_store.stored_screen_rows_sample(request.profile.id, key, existing_sample_rows())
            if sample and sample["rows"]:
                names = [f["field_name"] for f in ctx["fields"] if f.get("kind") in ("identifier", "name")]
                values = await run_store.used_identifier_values(request.profile.id, key, names)
                out = {
                    "existing_rows": sample["rows"], "existing_total": sample["total"],
                    "existing_version": sample["version_no"], "existing_values": values,
                }
        except Exception:  # noqa: BLE001
            logger.exception("generate: could not read the existing rows of %s -- generating without them", screen_name)
            out = {}

    try:
        id_names = key_history.identifier_field_names(ctx["fields"])
        history = await key_history.used_identifiers(request.profile.id, ctx.get("screen_id"), screen_name, id_names) if id_names else {}
        if history:
            merged: dict[str, dict[str, str]] = {}
            for name, vals in (out.get("existing_values") or {}).items():
                merged.setdefault(name, {}).update({key_history.norm(v): v for v in vals if v is not None})
            for name, vals in history.items():
                merged.setdefault(name, {}).update({key_history.norm(v): v for v in vals if v is not None})
            out["existing_values"] = {name: list(vals.values()) for name, vals in merged.items()}
            out["history_identifier_count"] = sum(len(v) for v in history.values())
    except Exception:  # noqa: BLE001
        logger.exception("generate: could not read the unique-key history of %s -- generating without it", screen_name)
    return out


async def _generate_job(job: job_store.Job, request: GenerateRequest) -> None:
    """The whole Generate run. Updates `job` as it goes so the page can show progress."""
    started = time.monotonic()  # real generation time, stored with the version
    domain_value = request.domain
    subdomain_value = request.subdomain or None
    # Raw, as-typed geography text, resolved to a real place by the first
    # screen's generation call and reused by every screen after that in
    # this same request (see Agents/data_generator_agent.py).
    raw_geography = request.geography

    logger.info(
        "generate: profile=%s mode=%s screens requested=%d job=%s",
        request.profile.id, request.profile.mode, sum(len(f.data_templates) for f in request.features), job.id,
    )

    log = job.log
    llm_usage.bind_tracker(job.tokens)  # every OpenAI call of this run is counted in job.tokens (service/token_usage.py)
    llm_usage.set_screen(None)
    mode_label = {"full": "Full", "partial": "Partial", "add": "Add to existing"}.get(request.profile.mode or "", "Partial")
    n_requested = sum(len(f.data_templates) for f in request.features)
    log.info(
        f"{mode_label} run for profile '{request.profile.name}': {n_requested} screen(s) requested"
        + (f", geography '{raw_geography}'" if raw_geography else "")
        + (f", domain '{domain_value}'" if domain_value else "")
        + (". New rows will be added to each screen's current version." if request.profile.mode == "add" else ". Each generated screen gets its next version.")
    )
    if not APM_ENABLED:
        log.info("APM is switched off (APM_ENABLED=false): rows are previews and cannot be pushed.")

    job.set_phase("preparing")
    log.info("Resolving the screens and checking which related screens are needed.")
    resolved = await _resolve_feature_screens(request.features)

    screen_contexts = await _build_contexts(resolved)

    # Phase 1b: relationships -- order parents first, add missing parents, find parent data to reuse
    rel = await _plan_relationships(request, screen_contexts)
    screen_contexts = rel["contexts"]

    for c in screen_contexts:
        name = c["screen_name"]
        if not c["ok"]:
            log.error(f"Could not prepare this screen: {plain_error(c['error'])}", name)
            continue
        src = {"kms": "KMS", "architecture_agent": "the screen's source code (GitLab)"}.get(c["fields_source"], c["fields_source"])
        log.info(f"Resolved to module {c['module']} (APM module '{c['apm_module']}'); {c['fields_total']} field(s) read from {src}.", name)
        if c.get("fields_capped"):
            log.warning(f"The screen has {c['fields_total']} fields; only the first {len(c['fields'])} are generated (MAX_FIELDS_PER_SCREEN).", name)
        res = c["apm_resolution"]
        if res.get("ok"):
            log.info("APM is ready for this screen: rows can be pushed.", name)
        else:
            log.warning(f"APM is not ready for this screen, so rows cannot be pushed: {res.get('error') or 'reason not given'}", name)
        if c.get("auto_added"):
            who = ", ".join(c.get("auto_added_for") or []) or "another screen"
            log.info(f"Added automatically because {who} needs it; generated before it.", name)

    plan = rel["plan"]

    # Parent data already in the profile database is reused (always, when available): load it now.
    sources: dict[str, dict] = {}
    owners: dict[str, str] = {}
    reused_results: list[ScreenResult] = []
    if plan:
        try:
            owners = await relationship_planner.table_owners()
            reused_ids = sorted({l["parent"] for l in plan["links"] if l["status"] == "reused"})
            stored_data = await run_store.stored_screen_data(request.profile.id, reused_ids, max_rows=MAX_REUSED_ROWS)
            sources.update(stored_data)
            for sid in reused_ids:
                data = stored_data.get(sid)
                if data is None:
                    log.warning(f"{plan['names'].get(sid, sid)} was expected in the stored data but could not be read; screens that need it get invented values.")
                    continue
                rr = _reused_result(sid, data)
                if APM_ENABLED:
                    # the APM check stored with the old version can be stale or missing: ask again, so the rows can be pushed
                    try:
                        rsid = data.get("screen_id") or sid
                        raliases = [rsid.split("_", 1)[1]] if "_" in rsid else ([rsid] if rsid else [])
                        rres = await resolve_for_generation(data.get("module") or "", rr.screen, raliases)
                        rr.apm_ready = bool(rres.get("ok"))
                        rr.apm_disabled_reason = None if rr.apm_ready else rres.get("error")
                    except Exception:  # noqa: BLE001
                        logger.exception("generate: APM check of reused screen %s failed", sid)
                reused_results.append(rr)
                log.info(f"Reusing {rr.screen}: {rr.row_count} row(s) already in your database (v{rr.reused_from_version}); not generated again.", rr.screen)
        except Exception:  # noqa: BLE001
            logger.exception("generate: could not load parent data -- screens will not be linked")
            log.warning("Parent data already in the database could not be read; screens that need it get invented values.")

    if plan:
        log.info("Generation order (parents first): " + " \u2192 ".join(plan["names"].get(s, s) for s in plan["order"]) + ".")
    elif any(c["ok"] for c in screen_contexts):
        log.warning("Related screens could not be worked out; screens are generated independently, in the order given.")

    # Publish the list of screens to the page: reused parents first, then the rest in generation order
    results_by_key: dict[int, ScreenResult] = {}
    for rr in reused_results:
        key = job.add_screen(
            screen=rr.screen, status="reused", screen_id=rr.screen_id, feature_name=rr.feature_name,
            row_count=rr.row_count, reused_from_version=rr.reused_from_version,
        )
        results_by_key[key] = rr
        job.add_result(key, rr.model_dump())
    for ctx in screen_contexts:
        if ctx["ok"]:
            ctx["_key"] = job.add_screen(
                screen=ctx["screen_name"], status="waiting", screen_id=ctx.get("screen_id"), feature_name=ctx["feature"].name,
                auto_added=bool(ctx.get("auto_added")), auto_added_for=ctx.get("auto_added_for") or [],
            )
        else:
            msg = plain_error(ctx["error"])
            key = job.add_screen(
                screen=ctx["screen_name"], status="failed", screen_id=ctx.get("screen_id"), feature_name=ctx["feature"].name, message=msg,
            )
            er = _error_result(ctx, msg)
            results_by_key[key] = er
            job.add_result(key, er.model_dump())
            ctx["_key"] = key

    if not any(c["ok"] for c in screen_contexts):
        first_error = next((c["error"] for c in screen_contexts if not c["ok"]), "Generation failed.")
        raise JobFailed(plain_error(first_error))

    # Phase 1b: dimension breakdown. The profile's dimensions (all of them, not only Industry and Geography) are read once
    # here, and the resulting brief goes to the picklist step and to every screen's generation below.
    dimension_brief = None
    if request.dimensions:
        log.info(f"Reading the profile's {len(request.dimensions)} dimension(s) before generating: "
                 + ", ".join(f"{d.name} = {d.value}" for d in request.dimensions) + ".")
        dimension_brief = await build_dimension_brief(
            request.profile.name,
            [d.model_dump() for d in request.dimensions],
            [c["screen_name"] for c in screen_contexts if c["ok"]],
        )
        if dimension_brief and dimension_brief.get("source") == "agent":
            log.info("Dimensions read: " + (dimension_brief.get("summary") or "ready") + ".")
        elif dimension_brief:
            log.warning("Could not interpret the dimensions with the model; the picks are passed to every screen as they are.")

    # The same dimensions as plain rules: currency, languages, country, size. What the picks say wins over the model.
    profile_rules = locale_rules.merge_rules(
        locale_rules.profile_rules([d.model_dump() for d in request.dimensions], raw_geography),
        (dimension_brief or {}).get("rules"),
    )
    if locale_rules.summary(profile_rules):
        log.info(
            "Dimension rules: " + locale_rules.summary(profile_rules) + ". A currency, language or country dropdown still "
            "uses all of its own options."
        )

    # Phase 2: entity-assignment consistency, grouped per resolved module
    # (same picklist-consistency goal as before -- a feature's picklists
    # should agree with other features resolved into the same module).
    entity_assignment_maps: dict[str, dict] = {}
    modules_present = sorted({c["module"] for c in screen_contexts if c["ok"]})
    for module in modules_present:
        picklist_field_names = sorted({
            f["field_name"]
            for c in screen_contexts if c["ok"] and c["module"] == module
            for f in c["fields"] if f.get("kind") == "picklist" and not (f.get("options") or f.get("allowed_values"))
        })
        entity_assignment_maps[module] = await build_entity_assignment_map(
            module=module,
            domain=domain_value,
            subdomain=subdomain_value,
            geography=raw_geography,
            picklist_field_names=picklist_field_names,
            dimension_brief=dimension_brief,
        )
        if picklist_field_names:
            n_pools = len(entity_assignment_maps[module])
            if n_pools:
                log.info(f"Module {module}: fixed value lists agreed for {n_pools} dropdown field(s) so screens use the same names.")
            else:
                log.warning(f"Module {module}: could not agree shared values for its dropdown fields; each screen picks its own.")

    # Phase 2b: the connected universe. One set of named entities (employees, customers, branches, departments, items ...) for
    # the whole profile, so the same name is the same entity on every screen, in this run and in later ones. It is only built
    # for the kinds the selected screens refer to; the checker then keeps every screen in line with it as it is generated.
    checker = consistency_check.Checker()
    universe = None
    ok_screens = [c for c in screen_contexts if c["ok"]]
    try:
        universe = await entity_registry.prepare_universe(
            request.profile.id,
            [(c["screen_name"], c["fields"]) for c in ok_screens],
            domain=domain_value, subdomain=subdomain_value, geography=raw_geography,
            dimensions=[d.model_dump() for d in request.dimensions],
            dimension_brief=dimension_brief,
            has_stored_data=bool(rel["stored"]),
            log=log,
        )
    except Exception:  # noqa: BLE001 -- the run goes on without the universe
        logger.exception("generate: could not prepare the connected universe")
        log.warning("The connected universe could not be prepared; names that appear on several screens may not match.")
    if universe is not None:
        checker.seed_universe({t: universe.pool(t, full=True) for t in universe.records})
    for sid, data in sources.items():          # parent screens already stored: later screens must agree with their names
        checker.observe(data.get("name") or sid, data.get("fields") or [], data.get("rows") or [])

    # Phase 3: per-screen row generation. geography starts as the raw
    # typed text; the first screen to run resolves it to a real place and
    # every screen after that (across every feature in this run, not just
    # within one module) reuses that resolved value.
    geography_for_next_screen = raw_geography
    geography_resolved_yet = False
    job.set_phase("running")

    def finish(key: int, result: ScreenResult, status: str, seconds: float | None = None) -> None:
        tokens_line = job.tokens.screen_line(result.screen)
        if tokens_line:
            log.info(f"Tokens used: {tokens_line}.", result.screen)
        results_by_key[key] = result
        job.add_result(
            key, result.model_dump(), status=status, row_count=result.row_count,
            message=result.message if status == "failed" else None, seconds=seconds,
        )

    for ctx in screen_contexts:
        if not ctx["ok"]:
            continue  # already shown as failed above
        if job.cancel_requested:
            not_started = [
                c for c in screen_contexts
                if c["ok"] and c["_key"] not in results_by_key and job.screens[c["_key"]]["status"] != "stopped"
            ]
            for c in not_started:
                job.update_screen(c["_key"], status="stopped", message="Stopped before this screen started.")
            log.warning(f"Stopped on request: {len(not_started)} screen(s) were not started.")
            break
        feat = ctx["feature"]
        key = ctx["_key"]
        llm_usage.set_screen(ctx["screen_name"])  # the OpenAI calls made from here on are counted for this screen

        apm_resolution = ctx["apm_resolution"]
        apm_ready = bool(apm_resolution.get("ok"))

        # Fields APM has rejected as duplicates before are unique keys (UOMName, not only UOMCode): mark them, so their
        # earlier values are remembered, kept out of the prompt and de-duplicated like codes.
        if apm_ready:
            flagged = unique_fields.flag_fields(ctx["fields"], await unique_fields.load(apm_resolution.get("schema_name")))
            if flagged:
                log.info(f"{flagged} field(s) are known unique keys in APM and are kept unique.", ctx["screen_name"])

        parent_values: dict[str, list] = {}
        notes: list[str] = []
        if plan:
            parent_values, field_notes = relationship_planner.parent_values_for(ctx["fields"], ctx.get("screen_id") or "", sources, owners)
            notes = relationship_planner.child_notes(plan, ctx.get("screen_id") or "", rel["stored"]) + field_notes

        sname = ctx["screen_name"]
        asked_rows = feat.row_count or request.row_count or None       # None = Auto: the volume planner decides
        existing = await _existing_context(request, ctx)
        vol_hint = (
            await volume_planner.screen_hint(ctx.get("screen_id"))
            if volume_planner.effective_mode(asked_rows, request.volume_mode) == "auto" else {}
        )
        if volume_planner.effective_mode(asked_rows, request.volume_mode) == "auto":
            size_floor, size_text = locale_rules.size_floor(profile_rules, volume_planner.auto_floor())
            if size_floor > vol_hint.get("case_floor", 0):
                vol_hint = {**vol_hint, "case_floor": size_floor, "case_text": size_text}

        # Option planning inputs: hierarchy fields that point at this same screen, and the fixed currency set when this
        # screen IS the currency master (every currency dropdown then cycles through all of them).
        self_parents = relationship_planner.self_parent_fields(ctx["fields"], ctx.get("screen_id") or "", owners) if owners else {}
        cur_owner = owners.get(option_plan.currency_table()) if owners else None
        sid_up = _up(ctx.get("screen_id"))
        seed_rows = option_plan.currency_set(profile_rules.get("currency")) if (sid_up and (sid_up == cur_owner or sid_up == "ADMIN_CURRENCY") and not existing.get("existing_rows")) else None
        vol = option_plan.plan_volume(
            ctx["fields"], parent_values, asked_rows,
            seed_count=len(seed_rows or []), existing_total=(existing.get("existing_total") or 0) if existing.get("existing_rows") else 0,
            volume_mode=request.volume_mode, case_floor=vol_hint.get("case_floor", 0), case_text=vol_hint.get("case_text", ""),
        )
        planned_rows = vol["rows"]

        # Currency / language / country: dropdown values repeat on purpose, so they are never treated as used-up keys.
        for items in locale_rules.locale_fields(ctx["fields"]).values():
            for f in items:
                if f["option_labels"] or f.get("fk_table"):
                    (existing.get("existing_values") or {}).pop(f["field_name"], None)
        aliases = locale_rules.currency_aliases((sources.get(cur_owner) or {}).get("rows") or []) if cur_owner else {}

        # Connected universe: which fields of this screen refer to a shared entity, and which record each row carries.
        entity_state: dict = {}
        bindings: list[dict] = []
        e_master = None
        if universe is not None:
            try:
                e_master = relationship_planner.entity_master(sname, ctx["fields"])
                bindings = relationship_planner.entity_bindings(
                    ctx["fields"], sname, skip=set(parent_values) | set(self_parents), master=e_master,
                )
                if bindings:
                    own_key = next((g["key_field"] for g in bindings if g["type"] == e_master and not g.get("ref") and g.get("key_field")), None)
                    used_keys: list = []
                    if e_master and own_key and request.profile.mode == "add":
                        # the master records this profile already stores for the screen: "add rows" continues with the others
                        stored_keys = await run_store.used_identifier_values(request.profile.id, profile_db.screen_key(ctx.get("screen_id"), sname), [own_key])
                        used_keys = list(stored_keys.get(own_key, []))
                    if e_master:
                        await universe.ensure(e_master, planned_rows + len(used_keys))
                    entity_fields = sorted({
                        f for g in bindings
                        for f in [g.get("key_field"), g.get("name_field"), *g["attr_fields"], *g["rel_key_fields"]] if f
                    })
                    for f in entity_fields:    # these values come from the universe, not from the used-keys history
                        (existing.get("existing_values") or {}).pop(f, None)
                    entity_state = {
                        "entity_bindings": bindings,
                        "entity_pool": universe.pools_for(bindings, e_master),
                        "entity_master": {"type": e_master, "skip_keys": used_keys} if e_master else None,
                        "entity_fields": entity_fields,
                    }
            except Exception:  # noqa: BLE001
                logger.exception("generate: could not link %s to the connected universe", sname)
                log.warning("This screen could not be linked to the connected universe; its names may not match other screens.", sname)
                entity_state, bindings = {}, []

        job.start_screen(key, planned_rows)
        for n in notes:
            log.info(n, sname)
        if request.profile.mode == "add":
            if existing.get("existing_rows"):
                n_used = sum(len(v) for v in existing["existing_values"].values())
                log.info(
                    f"Adding to v{existing['existing_version']} ({existing['existing_total']} row(s) now): "
                    f"{len(existing['existing_rows'])} existing row(s) are used as context and {n_used} used identifier/name value(s) are kept unique.",
                    sname,
                )
            else:
                log.info("No data stored for this screen yet, so this creates v1.", sname)
        if existing.get("history_identifier_count"):
            log.info(
                f"History: {existing['history_identifier_count']} unique-key value(s) were already generated or pushed for this screen; "
                "they are not reused (new keys continue after them).", sname,
            )
        log.info(f"Generating {planned_rows} row(s)" + (f" using {len(parent_values)} linked field(s)" if parent_values else "") + ".", sname)
        # server log only (not the run log shown in the page): how many model calls the rows need
        logger.info("generate: %s -> %d row(s), about %d row-generation call(s) (retries and review rounds not counted)", sname, planned_rows, calls_needed(planned_rows, ctx["fields"]))
        log.info(vol["reason"], sname)      # why this many rows (asked, raised for the combinations, or decided by Auto)
        for line in locale_rules.screen_effects(ctx["fields"], profile_rules):
            log.info(line, sname)
        screen_started = time.monotonic()

        initial_state = {
            "module": ctx["module"],
            "screen": ctx["screen_name"],
            "domain": domain_value,
            "subdomain": subdomain_value,
            "geography": geography_for_next_screen,
            "geography_already_resolved": geography_resolved_yet,
            "dimension_brief": dimension_brief,
            "profile_rules": profile_rules,
            "currency_aliases": aliases,
            "row_count": asked_rows,
            "volume_mode": request.volume_mode,
            "case_floor": vol_hint.get("case_floor", 0),
            "case_text": vol_hint.get("case_text", ""),
            "generated_fields": ctx["fields"],
            "apm_type_hints": apm_resolution.get("scalar_fields", {}) if apm_ready else {},
            "entity_assignment_map": entity_assignment_maps.get(ctx["module"], {}),
            "parent_values": parent_values,
            "self_parent_fields": self_parents,
            "seed_rows": seed_rows or [],
            **entity_state,
            **{k: v for k, v in existing.items() if k != "history_identifier_count"},
        }

        try:
            final_state = await _cancellable(job, generator_graph.ainvoke(initial_state))
        except Exception as e:
            logger.exception("Generation pipeline crashed for feature=%r (%s/%s)", feat.id, ctx["module"], ctx["screen_name"])
            log.error(f"Generation failed: {plain_error(e)}", sname)
            finish(key, _error_result(ctx, plain_error(e)), "failed")
            continue

        if final_state is _STOPPED:
            # Stop was pressed while this screen was being generated: it is dropped, and the next pass of the loop
            # marks the screens that never started as stopped and leaves the loop (finished screens are still stored).
            job.update_screen(key, status="stopped", message="Stopped while this screen was being generated.")
            log.warning("Stopped: this screen was dropped.", sname)
            continue

        if final_state.get("generation_error"):
            log.error(f"Generation failed: {plain_error(final_state['generation_error'])}", sname)
            finish(key, _error_result(ctx, plain_error(final_state["generation_error"])), "failed")
            continue

        if final_state.get("resolved_geography"):
            if not geography_resolved_yet:
                log.info(f"Geography '{raw_geography}' resolved to '{final_state['resolved_geography']}'; every later screen uses it.", sname)
            geography_for_next_screen = final_state["resolved_geography"]
            geography_resolved_yet = True

        rows = final_state.get("generated_rows") or []
        # Connected universe: every entity field carries exactly the record assigned to its row (the model was told so;
        # this makes sure of it), then the row is checked against the other screens.
        entity_assignments = final_state.get("entity_assignments") or []
        if rows and entity_assignments:
            forced = entity_assign.apply(rows, entity_assignments)
            if forced:
                log.info(f"{forced} value(s) were set to the connected entity record of their row.", sname)
        # A closed-list field (DomainType) shows a REAL option, never a dropdown prompt such as "Select Type", an empty cell or
        # a stray number: what is shown here is exactly what is pushed (the code is found from the label at push time).
        if rows:
            for n in option_plan.snap_to_options(rows, ctx["fields"], skip=set(parent_values or {})):
                notes.append(n)
                log.warning(n, sname)
        # An active flag (IsActive): most rows active, only a few inactive, real booleans in every row. A child screen
        # (Skill Group -> Skill Domain) can then only pick from a good pool of active parents.
        active_field = active_flags.find_field([f["field_name"] for f in ctx["fields"] if f.get("field_name")])
        if active_field and rows:
            split = active_flags.enforce_majority_active(rows, active_field)
            if split:
                log.info(f"{active_field}: {split[0]} active and {split[1]} inactive row(s) (most rows are active).", sname)
        if parent_values:
            replaced = relationship_planner.enforce_parent_values(rows, parent_values)
            if replaced:
                msg = f"{replaced} value(s) that did not come from a parent screen were replaced with parent values."
                notes.append(msg)
                log.warning(msg, sname)
        # Fit every text value to the smallest size limit known for its field (KMS, swagger, and widths learned from APM's
        # own errors), so a value that is too long for its database column is never generated in the first place.
        row_limits = column_limits.build_limits(
            ctx["fields"],
            apm_resolution.get("scalar_fields") if apm_ready else None,
            await column_limits.load(apm_resolution.get("schema_name")) if apm_ready else {},
        )
        if row_limits and rows:
            fitted_notes = column_limits.fit_rows(
                rows, row_limits, column_limits.code_field_names(ctx["fields"]), column_limits.unique_field_names(ctx["fields"])
            )
            for n in fitted_notes[:5]:
                log.warning(n, sname)
            if len(fitted_notes) > 5:
                log.warning(f"{len(fitted_notes) - 5} more value(s) were shortened to fit their size limits.", sname)
        consistency_notes: list[str] = []
        linked_entities: list[dict] = []
        if rows:
            try:
                consistency_notes = checker.check_screen(sname, ctx["fields"], rows, bindings, entity_state.get("entity_pool") or {})
                for n in consistency_notes:
                    log.warning(n, sname)
                if bindings and entity_assignments:
                    linked_entities = entity_assign.describe(bindings, entity_assignments, e_master)
                    log.info("Linked to the connected universe: " + "; ".join(
                        f"{e['label']} ({', '.join(e['fields'])})" + (" [master]" if e["role"] == "master" else "") for e in linked_entities
                    ) + ".", sname)
            except Exception:  # noqa: BLE001
                logger.exception("generate: consistency check of %s failed", sname)
        batches = final_state.get("generation_batches") or []
        took = round(time.monotonic() - screen_started, 1)
        option_notes = list(final_state.get("option_notes") or [])
        for n in option_notes:
            log.info(n, sname)
        if len(rows) < planned_rows:
            log.warning(f"Only {len(rows)} of {planned_rows} planned row(s) were produced (batches: {', '.join(map(str, batches)) or 'none'}).", sname)
        else:
            log.info(f"Generated {len(rows)} row(s) in {len(batches)} batch(es) ({', '.join(map(str, batches))}) in {took}s.", sname)
        if final_state.get("dedup_renamed"):
            log.info(f"{final_state['dedup_renamed']} identifier value(s) were already used (earlier in this batch or in history) and were renumbered to keep them unique.", sname)
        if plan and ctx.get("screen_id"):
            # Child screens may point at any row of this screen. When rows are being added to existing data, that
            # includes the rows that were already there (not only the new ones).
            source_rows = rows
            if existing.get("existing_rows"):
                already = await run_store.stored_screen_data(request.profile.id, [ctx["screen_id"]], max_rows=MAX_REUSED_ROWS)
                source_rows = ((already.get(_up(ctx["screen_id"])) or {}).get("rows") or []) + rows
            sources[_up(ctx["screen_id"])] = {"name": ctx["screen_name"], "fields": ctx["fields"], "rows": source_rows}
        finish(key, ScreenResult(
            status="ok",
            feature_id=feat.id, feature_name=feat.name, data_template=ctx["data_template"],
            resolved_via=ctx["resolved_via"],
            fields_source=ctx["fields_source"],
            screen=ctx["screen_name"],
            module=ctx["apm_module"],
            kms_module=ctx["module"],
            screen_id=ctx.get("screen_id"),
            resolved_path=ctx["resolved_path"],
            fields=ctx["fields"],
            rows=rows,
            row_count=len(rows),
            fields_total=ctx.get("fields_total"),
            fields_capped=bool(ctx.get("fields_capped")),
            apm_ready=apm_ready,
            apm_disabled_reason=None if apm_ready else apm_resolution.get("error"),
            resolved_geography=final_state.get("resolved_geography"),
            auto_added=bool(ctx.get("auto_added")),
            auto_added_for=ctx.get("auto_added_for") or [],
            relationship_notes=notes,
            option_notes=option_notes,
            linked_entities=linked_entities,
            consistency_notes=consistency_notes,
        ), "done", took)

    llm_usage.set_screen(None)
    summary_line = checker.totals()
    if summary_line:
        log.warning(summary_line)

    # Store this run in the profile's own database: a new version of each generated screen, or (mode "add") the new
    # rows added to each screen's current version. Best effort: never fails the request.
    # Screens in screens-list order (reused parents first). A reused parent is only recorded as "reused": its rows
    # stay in its own current version and are not copied.
    results = [results_by_key[k] for k in sorted(results_by_key)]
    to_store = results
    meta = {
        "top_up": request.profile.top_up,
        "mode": request.profile.mode,
        "domain": domain_value, "subdomain": subdomain_value, "geography": raw_geography,
        "resolved_geography": next((r.resolved_geography for r in results if r.resolved_geography), None),
        "row_count": request.row_count,
        "duration_seconds": round(time.monotonic() - started, 1),
    }
    generated = [r for r in results if r.status == "ok" and not r.reused]
    reused_n = sum(1 for r in results if r.reused)
    failed_n = sum(1 for r in results if r.status != "ok")
    total_rows = sum(r.row_count for r in generated)
    if job.cancel_requested and not generated:
        job.fail("Stopped before any screen was generated, so nothing was stored.")
        return
    log.info(
        f"Finished: {len(generated)} screen(s) generated" + (f", {reused_n} reused" if reused_n else "") + (f", {failed_n} failed" if failed_n else "")
        + f", {total_rows} new row(s), in {meta['duration_seconds']}s. Storing in the profile database."
    )
    tokens_total = job.tokens.total_line()
    if tokens_total:
        shared = job.tokens.screen_bucket(token_usage.SHARED)
        log.info(f"Tokens used by the whole run: {tokens_total}." + (f" By step: {job.tokens.stage_line()}." if job.tokens.stage_line() else ""))
        if shared and shared["calls"]:
            log.info(f"Of these, shared by every screen (dimension brief, entity pools, connected universe, screen lookup): {token_usage.line(shared)}.")
    else:
        log.warning("No token usage was recorded for this run.")
    meta["tokens"] = job.tokens.snapshot()
    meta["logs"] = list(log.entries)
    storage = await run_store.save_run(request.profile.id, meta, to_store)
    if storage.get("saved"):
        # remember every unique-key value of this generation, so the next one never reuses it
        await key_history.record_generated(request.profile.id, to_store)
        for sc in storage.get("screens") or []:
            if sc["action"] == "new_version":
                log.info(f"Stored as a new version: v{sc['version_no']} ({sc['rows_added']} row(s)).", sc["screen"])
            elif sc["action"] == "appended":
                log.info(
                    f"Added {sc['rows_added']} row(s) to the current version v{sc['version_no']}"
                    + (f" (now {sc['total_rows']} row(s))." if sc.get("total_rows") is not None else "."),
                    sc["screen"],
                )
        log.info(
            f"Saved as generation #{storage.get('seq_no')} in database {storage.get('db_name')}: "
            f"{storage.get('rows_saved')} row(s) stored."
        )
    else:
        log.error(f"The rows were generated but NOT stored in the profile database: {storage.get('error') or 'no reason given'}")

    job.complete(storage)


async def _generate_connected_job(job, request, session_token):
    from service.target_generation import ConnectedRunner, RegistryError, RunStopped
    from service.service_registry import dereference, norm

    llm_usage.bind_tracker(job.tokens)

    async def resolve(features):
        return await _build_contexts(await _resolve_feature_screens(features), connected=True)

    contexts = [] if request.replay_run_id else await resolve(request.features)
    brief = await build_dimension_brief(
        request.profile.name, [d.model_dump() for d in request.dimensions],
        [c["screen_name"] for c in contexts if c.get("ok")]) if request.dimensions and not request.replay_run_id else None
    rules = locale_rules.merge_rules(
        locale_rules.profile_rules([d.model_dump() for d in request.dimensions], request.geography),
        (brief or {}).get("rules"))

    async def generate(ctx, fields, pools, operation, existing_erp, picker):
        llm_usage.set_screen(ctx["screen_name"])
        generated_names = {norm(f["field_name"]) for f in fields}
        hints = {k: {**dereference(operation["spec"], v), "is_required": k in operation["schema"].get("required", [])}
                 for k, v in operation["schema"].get("properties", {}).items() if norm(k) in generated_names}
        # Existing ERP keys help the model avoid collisions. They are not random
        # replacement names or IDs from the profile's synthetic entity universe.
        existing_values = {}
        for f in fields:
            if f["field_name"] in pools:
                continue
            role = "Code" if norm(f["field_name"]).endswith("code") else "Name" if norm(f["field_name"]).endswith("name") else None
            if role and role in picker["columns"]:
                existing_values[f["field_name"]] = [r[role] for r in existing_erp if role in r]
        state = {
            "module": ctx["module"], "screen": ctx["screen_name"],
            "domain": request.domain, "subdomain": request.subdomain, "geography": request.geography,
            "dimension_brief": brief, "profile_rules": rules,
            "row_count": ctx["feature"].row_count or request.row_count,
            "volume_mode": request.volume_mode, "generated_fields": fields,
            "apm_type_hints": hints, "parent_values": pools, "existing_values": existing_values,
            "entity_assignment_map": {}, "entity_bindings": [], "entity_pool": {},
        }
        generated = await _cancellable(job, generator_graph.ainvoke(state))
        if generated is _STOPPED:
            raise RunStopped("Stopped during generation; saved ERP records were retained")
        if generated.get("generation_error"):
            raise RegistryError(plain_error(generated["generation_error"]))
        return generated.get("generated_rows") or []

    runner = ConnectedRunner(job, request, session_token, resolve, generate)
    await runner.run(contexts)


async def _run_job(job: job_store.Job, request: GenerateRequest, session_token: str | None = None) -> None:
    """Background wrapper: whatever happens, the job ends as completed or failed (the page is polling for that)."""
    try:
        if request.execution_mode == "connected":
            await _generate_connected_job(job, request, session_token)
        else:
            await _generate_job(job, request)
    except asyncio.CancelledError:
        # Stop pressed while the run was still preparing (before the first screen): nothing was generated yet.
        if not job.cancel_requested:
            raise
        job.log.warning("Stopped before any screen was generated.")
        job.fail("Stopped before any screen was generated, so nothing was stored.")
    except JobFailed as e:
        job.log.error(str(e))
        job.fail(str(e))
    except HTTPException as e:
        job.log.error(str(e.detail))
        job.fail(str(e.detail))
    except Exception as e:  # noqa: BLE001
        logger.exception("generate: job %s crashed", job.id)
        msg = plain_error(e)
        job.log.error(f"The run stopped unexpectedly: {msg}")
        job.fail(msg)


@app.post("/generate", response_model=GenerateStartResponse)
async def generate(request: GenerateRequest, raw_request: Request):
    """Starts a run in the background and returns at once. Follow it with GET /generate/{job_id}."""
    if request.replay_run_id and (request.execution_mode != "connected" or request.target_policy != "fresh"):
        raise HTTPException(status_code=400, detail="Stored replay requires connected mode and a fresh target")
    session_token = raw_request.headers.get("X-Apm-Session", "").strip()
    if request.execution_mode == "connected":
        if not APM_ENABLED:
            raise HTTPException(status_code=400, detail="APM is disabled; choose Preview or enable APM")
        connected_session = apm_auth.get_session(session_token)
        if connected_session is None:
            raise HTTPException(status_code=401, detail="Connect to the target APM database before generating and pushing")
        from service.target_run_cache import RunScope
        try:
            await profiles_service.bind_apm_target(
                request.profile.id, RunScope.from_session(request.profile.id, "preflight", connected_session).durable_context())
            apm_lookup.target_sql_settings(connected_session)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    running = job_store.active_job(request.profile.id)
    if running is not None:
        raise HTTPException(
            status_code=409,
            detail=f"A run for this profile is already in progress ({running.profile_name}). Wait for it to finish or stop it first.",
        )
    job = job_store.create_job(request.profile.id, request.profile.name, request.profile.mode)
    job.task = asyncio.create_task(_run_job(job, request, session_token or None))
    return GenerateStartResponse(job_id=job.id)


@app.get("/generate/active", response_model=ActiveJobResponse)
async def generate_active(profile_id: str | None = None):
    """The run still in progress (for one profile when profile_id is given), so a page that was closed or reloaded can follow it again."""
    job = job_store.active_job(profile_id)
    if job is None:
        return ActiveJobResponse()
    return ActiveJobResponse(job_id=job.id, profile_id=job.profile_id, profile_name=job.profile_name, mode=job.mode)


@app.post("/generate/{job_id}/cancel", response_model=JobStatusResponse)
async def generate_cancel(job_id: str):
    """Stops a run right away: the screen being generated is dropped, screens not yet started are skipped and screens that
    already finished are still stored. A run that is still preparing is cancelled outright (nothing to store yet)."""
    job = job_store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="This run is no longer available (the backend may have restarted).")
    if not job.finished and not job.cancel_requested:
        job.request_cancel()
        job.log.warning("Stop requested: stopping now. Screens already finished are kept.")
        if job.status == "preparing" and job.task is not None and not job.task.done():
            job.task.cancel()
    return JobStatusResponse(**job.snapshot())


@app.get("/generate/{job_id}", response_model=JobStatusResponse)
async def generate_status(job_id: str, log_from: int = 0, result_from: int = 0):
    """Progress of a run: the status of every screen, the log lines from log_from on and the finished screens
    (with rows) from result_from on. Pass log_next / result_next from the previous answer to get only what is new."""
    job = job_store.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail="This run is no longer available (the backend may have restarted). Anything already stored is in the profile's versions.",
        )
    return JobStatusResponse(**job.snapshot(log_from, result_from))


# ---------------------------------------------------------------------
# Plan -- what Generate will do about related screens (no generation, no LLM)
# ---------------------------------------------------------------------

@app.post("/plan", response_model=PlanResponse)
async def plan_generation(request: PlanRequest):
    """Fast, in-memory check run before generating: which selected screens need which parent screens, which parents
    will be generated first or reused from stored data, and which cannot be provided."""
    unresolved: list[str] = []
    screen_ids: list[str] = []
    for feat in request.features:
        for template in feat.data_templates:
            hit = await kms_catalog.lookup_screen(template)
            if hit is None or hit.get("generatable") is False:
                unresolved.append(template)
            elif hit["screen_id"] not in screen_ids:
                screen_ids.append(hit["screen_id"])
    if not screen_ids:
        return PlanResponse(unresolved=unresolved)

    stored_info = await run_store.stored_screen_info(request.profile_id) if request.profile_id else {}
    stored = {sid: v["version_no"] for sid, v in stored_info.items()}
    stored_rows = {sid: v["row_count"] for sid, v in stored_info.items()}
    plan = await relationship_planner.build_plan(screen_ids, auto_add=request.auto_add_parents, stored=stored)
    added = set(plan["auto_add"])
    order = [PlannedScreen(screen_id=s, name=plan["names"].get(s, s), auto_added=s in added) for s in plan["order"]]
    reused_ids = sorted({l["parent"] for l in plan["links"] if l["status"] == "reused"}, key=lambda s: plan["names"].get(s, s))
    reused = [
        PlannedScreen(screen_id=s, name=plan["names"].get(s, s), rows=stored_rows.get(s), version=stored.get(s))
        for s in reused_ids
    ]
    return PlanResponse(
        notices=[PlanNotice(**n) for n in relationship_planner.describe_plan(plan, stored, stored_rows)],
        order=order,
        auto_added=[p for p in order if p.auto_added],
        reused=reused,
        unresolved=unresolved,
    )


# ---------------------------------------------------------------------
# APM save — explicit, per-row, opt-in
# ---------------------------------------------------------------------

async def _screen_rules(screen_id: str | None) -> tuple[dict[str, dict[str, object]], dict[str, int], set[str]]:
    """From PIE, in one lookup:
      - {field name: {option label (lower case): the option's real code}}, so a pushed option is the exact code of the
        label shown in the row (2 = Direct Income) and is never guessed by text similarity;
      - {field name: max characters}, the field's size limit, so a value is never sent longer than its column allows;
      - the names of the fields that point at a parent screen (lookups): their values repeat on purpose, so they are never
        treated as unique keys.
    All are empty when PIE has nothing."""
    if not screen_id:
        return {}, {}, set()
    try:
        info = await kms_catalog.get_screen_fields(screen_id)
    except Exception:  # noqa: BLE001
        logger.exception("save-row: could not read the field rules of %s -- options are matched by label, sizes by APM's own limits", screen_id)
        return {}, {}, set()
    codes: dict[str, dict[str, object]] = {}
    limits: dict[str, int] = {}
    lookups: set[str] = set()
    for f in info.get("fields") or []:
        if f.get("fkTable"):
            lookups.add(f["name"])
        if f.get("options"):
            codes[f["name"]] = {str(o["label"]).strip().casefold(): o["value"] for o in f["options"]}
        ml = f.get("maxLength")
        if isinstance(ml, int) and not isinstance(ml, bool) and ml > 0:
            limits[f["name"]] = ml
    return codes, limits, lookups


# APM reports ONE problem per attempt (one too-long column, one duplicate key, one wrong type), so a row with several needs
# several attempts. Everything learned is remembered, so only the first rows of a screen ever need more than one.
MAX_FIX_RETRIES = int(os.getenv("SAVE_ROW_MAX_FIX_RETRIES", "25"))


@app.post("/verify-rows", response_model=VerifyRowsResponse)
async def verify_rows(request: VerifyRowsRequest):
    return await row_verifier.verify(
        profile_id=request.profile_id,
        module=request.module,
        screen=request.screen,
        screen_id=request.screen_id,
        fields=request.fields,
        rows=[r.model_dump() for r in request.rows],
        domain=request.domain,
        geography=request.geography,
        use_agent=request.use_agent,
    )


@app.post("/save-row", response_model=SaveRowResponse)
async def save_row(request: SaveRowRequest, raw_request: Request):
    # The person connected to an APM target (Connect on the Generator page): the browser sends that session's id. The
    # real Login header and the target's APM server are kept here (service/apm_auth.py), never typed or pasted.
    token = raw_request.headers.get("X-Apm-Session", "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Connect to an APM target first (choose the target and enter its password).")
    session = apm_auth.get_session(token)
    if session is None:
        raise HTTPException(
            status_code=401,
            detail="The APM connection has ended (it expires after a while, and ends when the server restarts). Connect to the APM target again.",
        )
    login = session.header              # the Login header as a dict: row mapping reads the identity/audit fields from it
    login_header = session.header_text  # the same, as the text APM receives in the Login header

    if request.profile_id:
        from service.target_run_cache import RunScope
        try:
            await profiles_service.bind_apm_target(
                request.profile_id, RunScope.from_session(request.profile_id, "manual", session).durable_context())
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    if request.profile_id and await run_store.is_connected_row(
        request.profile_id, request.row_id, request.screen_id, request.screen, request.row
    ):
        raise HTTPException(status_code=409, detail=(
            "This row belongs to a connected run. Manual re-push is disabled to prevent duplicate records "
            "or reusing IDs in another ERP target. Reconcile its recorded outcome with the original target first."
        ))

    row_fields = list(request.row.keys())  # the generated row's own field names help pick the right module
    original_row = copy.deepcopy(request.row)  # as received: used to find the stored row afterwards, whatever the mapping does
    push_target = session.database or session.target_name  # which APM database this row goes to
    resolution = await resolve_apm_schema(request.module, request.screen, field_hints=row_fields)
    if not resolution.get("ok"):
        if request.profile_id:
            await run_store.record_push(
                request.profile_id, ok=False, message=str(resolution.get("error") or "Not saved"), target=push_target,
                row_id=request.row_id, screen_id=request.screen_id, screen=request.screen, row=original_row,
            )
        return SaveRowResponse(ok=False, error=resolution.get("error"), login_warnings=login_warnings(login))

    option_codes, kms_limits, lookup_fields = await _screen_rules(request.screen_id)
    schema_name = resolution.get("schema_name")
    learned = await column_limits.load(schema_name)
    learned_types = await field_types.load(schema_name)      # the REAL JSON type APM wants per field (learned from its errors)
    learned_vals = await learned_values.load(schema_name)    # values the database needed for fields the row does not carry
    fixer = PushFixer(schema_name, resolution["scalar_fields"], learned_types, learned_vals)
    overrides: dict[str, str] = {}        # {field: new value} for values that collided with a unique key already in APM
    originals: dict[str, str] = {}        # {field: the value as generated}, the base for every new variant
    fix_notes: list[str] = []

    async def attempt(res: dict):
        m = await map_row_to_schema(
            request.row, res["scalar_fields"], request.screen, login, option_codes, learned, kms_limits,
            learned_types, learned_vals,
        )
        if m.get("invalid_options"):
            # Never send a value that is not what the row shows: say which cell is wrong instead.
            return m, {
                "ok": False, "status_code": None, "response": None, "detail": None, "url": None,
                "error": "Not sent: " + "; ".join(m["invalid_options"]) + ". Fix the value in the row and push it again.",
            }
        for fname, new_value in overrides.items():
            if fname in m["body"]:
                m["body"][fname] = new_value
        fixer.apply(m["body"])  # candidate values under test for fields the row does not carry
        # Parent ids (Skill Group -> DomainId): APM wants ITS id of the parent, which only exists once the parent was
        # saved. Look it up by the code the row carries. A parent that is not in APM stops the row with a clear reason.
        fk = await apm_lookup.fill_foreign_ids(
            body=m["body"], row=request.row, scalar_fields=res["scalar_fields"],
            required={k for k, v in res["scalar_fields"].items() if (v or {}).get("is_required")},
            path_prefix=res["path_prefix"], module_name=res.get("module") or request.module,
            api_host=session.api_host, login_header=login_header, scope=push_target or "",
        )
        m["adjusted_fields"] = [*m.get("adjusted_fields", []), *fk["notes"]]
        if fk["errors"]:
            return m, {
                "ok": False, "status_code": None, "response": None, "detail": None, "url": None,
                "error": " ".join(fk["errors"]),
            }
        r = await execute_save(res["path_prefix"], res["endpoint_path"], login_header, m["body"], session.api_host)
        return m, r

    def limit_of(field: str) -> int | None:
        known = [
            x for x in (
                (resolution["scalar_fields"].get(field) or {}).get("maxLength"),
                kms_limits.get(field),
                learned.get(column_limits.norm(field)),
            )
            if isinstance(x, int) and not isinstance(x, bool) and x > 0
        ]
        return min(known) if known else None

    mapping, result = await attempt(resolution)

    # The remembered location can go stale (endpoint moved). A 404 means "not there": forget it, search again, retry once.
    if not result["ok"] and result.get("status_code") == 404:
        fresh = await resolve_apm_schema(request.module, request.screen, force_refresh=True, field_hints=row_fields)
        if fresh.get("ok") and fresh["endpoint_path"] != resolution["endpoint_path"]:
            resolution = fresh
            schema_name = resolution.get("schema_name")
            learned = await column_limits.load(schema_name)
            learned_types = await field_types.load(schema_name)
            learned_vals = await learned_values.load(schema_name)
            fixer = PushFixer(schema_name, resolution["scalar_fields"], learned_types, learned_vals)
            mapping, result = await attempt(resolution)

    # Rejections put right here, because APM says exactly what is wrong and the fix cannot hurt the data:
    #  1. A value too long for its database column: APM names the column and keeps the part that fits, which tells us the
    #     column's width. Remember it (for every user, from now on), fit the row to it and send it again.
    #  2. A value that already exists under a UNIQUE key (UOMName 'Kilograms', not only codes): remember the value and the
    #     field, give the row a new value ('Kilograms 2') and send it again. The change is reported in adjusted_fields.
    #  3. A value of the wrong kind (a number where APM's real DTO wants text): the real type is remembered, the value converted.
    #  4. A field the row does not carry that the database needs (CHECK constraint, NOT NULL): harmless candidate values are
    #     tried, one per attempt, and the accepted one is remembered (service/push_fixer.py). Always reported as unverified.
    # APM reports one problem per attempt, so this repeats until the row is accepted or the error is of another kind.
    attempts_for: dict[str, int] = {}
    taken_for: dict[str, set[str]] = {}
    for _ in range(MAX_FIX_RETRIES):
        if result["ok"]:
            break
        errors = apm_errors.collect_errors(result.get("response"))  # every shape APM uses, "Field: reason" for field errors
        changed = False

        for t in column_limits.parse_truncations(errors):
            field = column_limits.locate_field(mapping["body"], t["column"], t["value"])
            width = len(t["value"])
            if field and width > 0 and learned.get(column_limits.norm(field), width + 1) > width:
                await column_limits.learn(schema_name, field, width)
                learned[column_limits.norm(field)] = width
                changed = True

        dups = unique_fields.parse_duplicates(errors)
        if dups:
            seen_row = {**request.row, **mapping["body"]}
            await key_history.record_duplicate_from_error(
                request.profile_id, request.screen_id, request.screen, seen_row, " ".join(errors), schema_name
            )
            for dup in dups:
                for field in unique_fields.locate_fields(mapping["body"], dup):
                    if field not in taken_for:
                        used = {}
                        if request.profile_id:
                            used = await key_history.used_identifiers(request.profile_id, request.screen_id, request.screen, [field])
                        taken_for[field] = {key_history.norm(v) for v in used.get(field, [])}
                    originals.setdefault(field, mapping["body"][field])
                    attempts_for[field] = attempts_for.get(field, 0) + 1
                    taken_for[field].add(key_history.norm(mapping["body"][field]))
                    new_value = unique_fields.variant(field, originals[field], limit_of(field), taken_for[field], attempts_for[field])
                    if new_value is not None:
                        overrides[field] = new_value
                        changed = True

        if await fixer.react(mapping, result):
            changed = True

        if not changed:
            break
        mapping, result = await attempt(resolution)

    for fname, new_value in overrides.items():
        if fname in mapping["body"] and result["ok"]:
            fix_notes.append(f"{fname}: '{originals.get(fname)}' -> '{new_value}' (the original already exists in APM under a unique key)")

    pushed_values: dict[str, object] = {}
    if result["ok"]:
        # What APM now holds must equal what the screen shows. Text the push had to change (a code that already existed in APM,
        # a value cut to its column width) is written back to the row; the response lists it so the screen can show it too.
        for k, v in mapping["body"].items():
            if k in original_row and isinstance(v, str) and isinstance(original_row[k], str) and original_row[k] != v:
                pushed_values[k] = v
        note = apm_lookup.remember_saved(
            response=result.get("response"), body=mapping["body"], row=original_row,
            scalar_fields=resolution["scalar_fields"], api_host=session.api_host, scope=push_target or "",
        )
        if note:
            fix_notes.append(note)
        await fixer.on_success()  # what was under test is now known to satisfy the database: remember it for everyone
        if os.getenv("VERIFY_ACTIVE_AFTER_PUSH", "1") != "0":
            warning = await apm_lookup.verify_active(
                body=mapping["body"], row=request.row, endpoint_path=resolution["endpoint_path"],
                path_prefix=resolution["path_prefix"], module_name=resolution.get("module") or request.module,
                api_host=session.api_host, login_header=login_header,
            )
            if warning:
                fix_notes.append(f"WARNING: {warning}")
    already = " ".join(mapping.get("adjusted_fields", []))
    for note in fixer.notes():
        if note.split(":", 1)[0] + ":" not in already:
            fix_notes.append(note)  # each says "unverified" in its own words; Batch 2 gives them a list of their own
    if not result["ok"]:
        # Say plainly what the system could not fix, so the push log never shows only "One or more errors occurred!".
        why = fixer.explain()
        if why:
            result["error"] = f"{result.get('error') or 'Not saved'} — {why}"
            result["detail"] = f"{result['detail']} — {why}" if result.get("detail") else why

    logger.info(
        "save-row: screen=%r db=%r user=%r -> %s ok=%s",
        request.screen, login.get("DatabaseName"), login.get("UserCode"), result.get("url"), result["ok"],
    )

    # remember what APM now holds: accepted rows, and values APM itself says already exist
    if result["ok"]:
        pushed_row = dict(request.row)
        for k, v in mapping["body"].items():
            if k in pushed_row and isinstance(v, str) and isinstance(pushed_row[k], str) and pushed_row[k] != v:
                pushed_row[k] = v  # a value shortened to fit its column: that is the key APM holds now
        await key_history.record_pushed(
            request.profile_id, request.screen_id, request.screen, pushed_row,
            await unique_fields.load(schema_name), lookup_fields,
        )
    else:
        await key_history.record_duplicate_from_error(
            request.profile_id, request.screen_id, request.screen, {**request.row, **mapping["body"]},
            f"{result.get('error') or ''} {result.get('detail') or ''}", schema_name,
        )

    # keep the outcome on the stored row, so the profile's data page shows it later
    if request.profile_id:
        reason = None
        if not result["ok"]:
            reason = str(result.get("error") or "Not saved")
            if result.get("detail") and str(result["detail"]) not in reason:
                reason = f"{reason} — {result['detail']}"
        await run_store.record_push(
            request.profile_id, ok=bool(result["ok"]), message=reason, target=push_target,
            row_id=request.row_id, screen_id=request.screen_id, screen=request.screen, row=original_row,
            pushed_values=pushed_values or None,
        )

    return SaveRowResponse(
        pushed_values=pushed_values,
        ok=result["ok"], status_code=result["status_code"],
        error=result["error"], detail=result.get("detail"), url=result.get("url"),
        response=result["response"],
        missing_required_fields=mapping["missing_required_fields"],
        unmatched_apm_fields=mapping["unmatched_apm_fields"],
        unmatched_frontend_fields=mapping["unmatched_frontend_fields"],
        filled_from_login=mapping.get("filled_from_login", []),
        adjusted_fields=[*mapping.get("adjusted_fields", []), *fix_notes],
        login_warnings=login_warnings(login),
    )
