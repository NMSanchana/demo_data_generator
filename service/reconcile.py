"""Recover an ERP write whose outcome was not confirmed (the Save reached the ERP, the ID or the local checkpoint did not).

What is kept: right before every ERP Save, `record_pending` stores the row, its parent IDs and the screen description under
`dd_runs.params.pending_row` (next to the existing `pending_write` flag). `reconcile` then finds the record in the ERP through
the screen's own picker (inactive records included), adopts its ID, reads it back, checkpoints it and clears the flag.
"""
import json
import logging
from types import SimpleNamespace

from models import ScreenResult
from service import apm_auth, run_store
from service.service_registry import RegistryError, norm, record_value, response_record

logger = logging.getLogger(__name__)

FIELD_KEYS = ("field_name", "link_field", "fk_table", "fk_column", "primary_key", "max_length", "required",
              "options", "lookup_source", "db_table", "db_column", "label", "kind", "type")


async def record_pending(profile_id, run_id, screen_id, manifest, row, ctx, node, ids, display_names):
    """Store what is needed to find this row in the ERP later. Raises if it cannot be stored (the Save is then not sent)."""
    pool = await run_store._profile_pool(profile_id)
    if pool is None:
        raise RuntimeError("Profile database unavailable; ERP save was not attempted")
    detail = {
        "screen_id": screen_id, "key": manifest["key"], "row": row, "manifest": manifest, "ids": ids,
        "display_names": sorted(display_names or []), "save_path": node["save_path"],
        "id_field": node.get("id_field"), "screen": ctx["screen_name"], "module": ctx.get("apm_module"),
        "kms_module": ctx.get("module"), "feature_id": ctx["feature"].id, "feature_name": ctx["feature"].name,
        "fields_source": ctx.get("fields_source"), "resolved_via": ctx.get("resolved_via"),
        "fields": ctx["fields"],
    }
    async with pool.acquire() as conn:
        result = await conn.execute("UPDATE dd_runs SET params=params || $2::jsonb WHERE id=$1",
                                    run_id, {"pending_row": json.loads(json.dumps(detail, default=str))})
        if result != "UPDATE 1":
            raise RuntimeError("Cannot record the ERP write details; ERP save was not attempted")


async def pending(profile_id):
    """The newest unconfirmed write of the profile, or None."""
    pool = await run_store._profile_pool(profile_id)
    if pool is None:
        return None
    async with pool.acquire() as conn:
        run = await conn.fetchrow("SELECT id, params, mode, domain, subdomain, geography FROM dd_runs "
                                  "WHERE params ? 'pending_write' ORDER BY id DESC LIMIT 1")
    if not run:
        return None
    params = run_store._as_json(run["params"]) or {}
    return {"run_id": run["id"], "params": params, "write": params.get("pending_write") or {},
            "row": params.get("pending_row"), "mode": run["mode"], "domain": run["domain"],
            "subdomain": run["subdomain"], "geography": run["geography"]}


def describe(found):
    write, row = found["write"], found.get("row") or {}
    screen = row.get("screen") or write.get("screen_id")
    return f"run {found['run_id']}, screen {screen}, row key {write.get('key')}"


async def assert_clear(profile_id):
    found = await pending(profile_id)
    if found:
        raise ValueError(
            f"An ERP write is unconfirmed ({describe(found)}). Call POST /apm/reconcile with this profile_id "
            "to adopt the record that already exists in the ERP, or to release the lock when it was not saved.")


async def clear(profile_id, run_id):
    pool = await run_store._profile_pool(profile_id)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE dd_runs SET params=params - 'pending_write' - 'pending_row' WHERE id=$1", run_id)


async def reconcile(profile_id, token, discard=False):
    """Returns {status, ...}: nothing_pending | adopted | not_saved | discarded | blocked (the lock stays, reason says why)."""
    from service.job_store import Job
    from service.target_generation import ConnectedRunner, match_record

    found = await pending(profile_id)
    if not found:
        return {"status": "nothing_pending", "message": "No unconfirmed ERP write for this profile."}
    where = describe(found)
    if discard:
        await clear(profile_id, found["run_id"])
        return {"status": "discarded", "run_id": found["run_id"],
                "message": f"Lock released for {where}. Nothing was adopted; check the ERP for a leftover record."}
    detail = found["row"]
    if not detail:
        return {"status": "blocked", "run_id": found["run_id"],
                "message": f"{where} was written by an older version that did not keep the row. Look the record up in the ERP "
                           "and call again with discard=true to release the lock."}
    session = apm_auth.get_session(token)
    if session is None:
        return {"status": "blocked", "run_id": found["run_id"], "message": "Connect to the target first (X-Apm-Session)."}
    context = (found["params"].get("target_context") or {})
    if context.get("database") and str(context["database"]).lower() != str(session.database or "").lower():
        return {"status": "blocked", "run_id": found["run_id"],
                "message": f"The pending write belongs to database {context['database']}, but this session is on {session.database}."}

    request = SimpleNamespace(profile=SimpleNamespace(id=profile_id, mode=found["mode"]), domain=found["domain"],
                              subdomain=found["subdomain"], geography=found["geography"], replay_run_id=None,
                              target_policy="fresh", auto_add_parents=False)
    runner = ConnectedRunner(Job(profile_id, "reconcile"), request, token, None, None)
    if not getattr(runner.registry, "pickers", None):
        await runner.registry.load_pickers()
    sid, row, fields = detail["screen_id"], detail["row"], detail["fields"]
    picker = runner.registry.screen_picker(detail["save_path"])
    try:
        records = await runner.lookup(picker, fresh=True, include_inactive=True)
        record = match_record(records, row, fields, picker, sid, {})
    except RegistryError as exc:
        return {"status": "blocked", "run_id": found["run_id"], "message": f"{where}: {exc}"}
    if record is None:
        await clear(profile_id, found["run_id"])
        return {"status": "not_saved", "run_id": found["run_id"],
                "message": f"{where}: the record is not in the ERP, so nothing was created. The lock is released."}

    rid = record_value(record, picker["id"], source=picker["path"])
    try:
        op, id_field = await runner.registry.read_operation(detail["save_path"], session.api_host)
        query = {id_field: rid}
        header = {norm(k): v for k, v in session.header.items()}
        for p in op["parameters"]:
            if p.get("in") == "query" and p["name"] != id_field:
                if norm(p["name"]) in header:
                    query[p["name"]] = header[norm(p["name"])]
                elif p.get("required") and "default" not in p.get("schema", {}):
                    raise RegistryError(f"Get service requires unmapped parameter {p['name']}")
                elif "default" in p.get("schema", {}):
                    query[p["name"]] = p["schema"]["default"]
        stored = response_record(await runner.call(op, query=query), id_field, rid)
    except RegistryError as exc:
        return {"status": "blocked", "run_id": found["run_id"], "message": f"{where}: read-back failed: {exc}"}

    actual = {}
    for f in fields:
        name = f["field_name"]
        match = [v for k, v in stored.items() if norm(k) == norm(name)]
        if len(match) == 1:
            actual[name] = match[0]
        elif not match and name in detail.get("display_names", []) and name in row:
            actual[name] = row[name]        # parent display value; the Get DTO does not return it
    for linked, expected in (detail.get("ids") or {}).items():
        got = [v for k, v in stored.items() if norm(k) == norm(linked)]
        if got and str(got[0]) != str(expected):
            return {"status": "blocked", "run_id": found["run_id"],
                    "message": f"{where}: the ERP record points to {linked}={got[0]}, expected {expected}; review it."}
    actual[id_field] = rid

    result = ScreenResult(status="ok", screen=detail["screen"], screen_id=sid, feature_id=detail["feature_id"],
                          feature_name=detail["feature_name"], module=detail["module"], kms_module=detail["kms_module"],
                          fields=fields, fields_source=detail["fields_source"], resolved_via=detail["resolved_via"],
                          execution_mode="connected", apm_ready=True, target_database=session.database)
    result.rows, result.row_count = [actual], 1
    result.row_manifest = [detail["manifest"]]
    result.push_results = [{"index": 0, "status": "saved", "erp_id": rid}]
    params = found["params"]
    meta = {"mode": found["mode"], "domain": found["domain"], "subdomain": found["subdomain"],
            "geography": found["geography"], "connected_job_id": params.get("connected_job_id"),
            "target_context": params.get("target_context"), "dependency_plan": params.get("dependency_plan"),
            "checkpoint_run_id": found["run_id"], "erp_first": True}
    saved = await run_store.save_run(profile_id, meta, [result])
    if not saved.get("saved"):
        return {"status": "blocked", "run_id": found["run_id"],
                "message": f"{where}: found in the ERP (ID {rid}) but could not be stored: {saved.get('error')}"}
    await clear(profile_id, found["run_id"])
    await run_store.finish_connected_run(profile_id, found["run_id"], "partial", params.get("logs") or [])
    return {"status": "adopted", "run_id": found["run_id"], "erp_id": rid,
            "message": f"{where}: the record already existed in the ERP (ID {rid}); it was read back, stored and the lock is released."}