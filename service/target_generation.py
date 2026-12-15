"""Connected generation: resolve parents, save/read ERP, store confirmed rows, then children.

Raw ERP responses are temporary RunCache entries. Database writes are limited to
the existing profile rows/run progress and a credential-free target context.
"""

import asyncio
import copy
import json
import re
from uuid import uuid4

import httpx
from jsonschema import Draft7Validator, FormatChecker

from models import ResolvedFeature, ScreenResult
from service import apm_auth, kms_catalog, relationship_planner, run_store, active_flags, reconcile, stored_push
from service.apm_client import business_error
from service.apm_lookup import extract_saved_id, read_target_sql_record, target_sql_settings, find_target_sql_record
from service.apm_session import clean_header, system_values
from service.service_registry import ServiceRegistry, RegistryError, norm, dereference, record_value, response_records, response_record
from service.target_run_cache import RunCache, RunScope


class RunStopped(RuntimeError):
    pass


class UnknownSave(RuntimeError):
    pass


def validation_schema(spec, schema, depth=0):
    if depth > 30:
        raise RegistryError("Request schema recursion exceeds the supported depth")
    schema = dereference(spec, schema)
    # OpenAPI 3.0 nullable is not a JSON Schema keyword.
    if schema.get("nullable") and isinstance(schema.get("type"), str):
        schema["type"] = [schema["type"], "null"]
    for key in ("properties", "$defs", "definitions"):
        if key in schema:
            schema[key] = {k: validation_schema(spec, v, depth + 1) for k, v in schema[key].items()}
    if isinstance(schema.get("items"), dict):
        schema["items"] = validation_schema(spec, schema["items"], depth + 1)
    for key in ("oneOf", "anyOf", "allOf"):
        if key in schema:
            schema[key] = [validation_schema(spec, v, depth + 1) for v in schema[key]]
    return schema


def validate_body(operation, body):
    schema = validation_schema(operation["spec"], operation["schema"])
    errors = list(Draft7Validator(schema, format_checker=FormatChecker()).iter_errors(body))
    if errors:
        raise RegistryError("Request validation: " + "; ".join(
            f"{'.'.join(map(str, e.path)) or 'body'}: {e.message}" for e in errors[:8]))


def coerce(value, schema):
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((v for v in kind if v != "null"), None)
    if value is None:
        return value
    if kind == "integer" and isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    if kind == "number" and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            pass
    if kind == "boolean" and isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    if kind == "string" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return value


def build_body(operation, row, fields, login, linked_ids, omitted):
    """Exact field mapping, documented defaults and session values; no SQL/fuzzy IDs."""
    schema = operation["schema"]
    props = schema.get("properties", {})
    field_map = {norm(f["field_name"]): f for f in fields}
    supplied = {norm(k): v for k, v in row.items() if k not in omitted}
    supplied.update({norm(k): v for k, v in linked_ids.items()})
    always, _ = system_values(login)
    identity = {norm(k): v for k, v in {**login, **always}.items()}
    body = {}
    for name, raw in props.items():
        prop = dereference(operation["spec"], raw)
        if prop.get("readOnly"):
            continue
        key = norm(name)
        f = field_map.get(key, {})
        # Primary IDs belong to ERP. A documented default may be required on create.
        if f.get("primary_key"):
            if "default" in prop:
                body[name] = prop["default"]
            continue
        if key in identity and (key.endswith("id") or key in {norm(k) for k in always}):
            body[name] = coerce(identity[key], prop)
        elif key in supplied:
            value = supplied[key]
            options = f.get("options") or []
            matches = [o.get("value") for o in options if str(o.get("label", "")).casefold() == str(value).casefold()]
            if len(matches) == 1:
                value = matches[0]
            elif options and not any(str(o.get("value")).casefold() == str(value).casefold() for o in options):
                raise RegistryError(f"{name}: value is not an allowed ERP option")
            allowed = f.get("allowed_values") or []
            if not options and allowed and all(isinstance(v, (str, int, float, bool)) for v in allowed):
                if not any(str(v).casefold() == str(value).casefold() for v in allowed):
                    raise RegistryError(f"{name}: value is not an allowed ERP option")
            body[name] = coerce(value, prop)
        elif "default" in prop:
            body[name] = copy.deepcopy(prop["default"])
    validate_body(operation, body)
    return body


_ROLES = ("Code", "Name", "Title")


def _own_fields(fields, picker, own_screen, owners):
    """Fields that describe the record itself, not a parent: no link, a link to the screen's own ID
    (DomainCode/DomainName -> DomainId on Skill Domain), or a table owned by this screen."""
    own_ids = {norm(f["field_name"]) for f in fields if f.get("primary_key")}
    picker_id = norm((picker or {}).get("id"))
    if picker_id:
        own_ids.add(picker_id)
    return [f for f in fields
            if not f.get("link_field") or norm(f.get("link_field")) in own_ids
            or owners.get(str(f.get("fk_table", "")).upper()) == own_screen]


def _column_for(columns, role, field_name):
    """The picker column for one role: exact role (Code), else the field's own name (DomainCode), else a column that
    ends with the role. More than one candidate at a step means no answer; nothing is guessed."""
    wanted_role, wanted_field = norm(role), norm(field_name)
    for test in (lambda c: norm(c) == wanted_role, lambda c: norm(c) == wanted_field,
                 lambda c: norm(c).endswith(wanted_role)):
        found = [c for c in columns if test(c)]
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            return None
    return None


def _same_value(erp_value, wanted, limit=None):
    """Equal ignoring case/space, or equal after the ERP shortened the value to the column length."""
    erp = str(erp_value).strip().casefold()
    if erp == wanted:
        return True
    try:
        limit = int(limit) if limit else 0
    except (TypeError, ValueError):
        limit = 0
    return bool(limit and len(wanted) > limit and erp == wanted[:limit])


def match_record(records, row, fields, picker, own_screen, owners):
    """Match the record's own code/name/title columns. Ambiguous matches never choose a row."""
    own = _own_fields(fields, picker, own_screen, owners)
    tests = []
    for role in _ROLES:
        candidates = [f for f in own if norm(f["field_name"]).endswith(norm(role))
                      and row.get(f["field_name"]) not in (None, "")]
        if len(candidates) != 1:
            continue
        column = _column_for(picker["columns"], role, candidates[0]["field_name"])
        if column:
            tests.append((column, str(row[candidates[0]["field_name"]]).strip().casefold(),
                          candidates[0].get("max_length")))
    if not tests:
        raise RegistryError("Cannot identify the record's own unique code/name for duplicate checking")
    # Codes take precedence. Do not match an unrelated descriptive field.
    column, value, limit = tests[0]
    found = [r for r in records if _same_value(record_value(r, column, source=picker.get("path")), value, limit)]
    if len(found) > 1:
        raise RegistryError(f"Multiple ERP records match {column}={value}; explicit selection is required")
    if found:
        for extra_column, expected, extra_limit in tests[1:]:
            if not _same_value(record_value(found[0], extra_column, source=picker.get("path")), expected, extra_limit):
                raise RegistryError(f"Existing {column}={value} has a different {extra_column}; review this record")
    return found[0] if found else None


def sql_key(fields, row, picker=None, own_screen=None, owners=None):
    """(table, {column: value}) that identifies the saved record in the target table PIE names, or None when PIE does not
    give one table and a column for the record's own code/name/title. Values are cut to the field's max length."""
    own = _own_fields(fields, picker, own_screen, owners or {})
    tables, match = set(), {}
    for role in _ROLES:
        candidates = [f for f in own if norm(f["field_name"]).endswith(norm(role))
                      and row.get(f["field_name"]) not in (None, "")]
        if len(candidates) != 1 or not candidates[0].get("db_table") or not candidates[0].get("db_column"):
            continue
        value = str(row[candidates[0]["field_name"]]).strip()
        try:
            limit = int(candidates[0].get("max_length") or 0)
        except (TypeError, ValueError):
            limit = 0
        match[candidates[0]["db_column"]] = value[:limit] if limit and len(value) > limit else value
        tables.add(candidates[0]["db_table"])
    return (next(iter(tables)), match) if len(tables) == 1 and match else None


class ConnectedRunner:
    def __init__(self, job, request, token, resolve, generate, registry=None):
        self.job, self.request, self.token = job, request, token
        self.resolve, self.generate = resolve, generate
        self.registry = registry or ServiceRegistry()
        session = self.session()
        self.cache = RunCache(RunScope.from_session(request.profile.id, job.id, session))
        self.context = self.cache.scope.durable_context()
        self.contexts, self.keys, self.done, self.failed = {}, {}, set(), {}
        self.stack = []
        self.owners = {}
        self.storage = None
        self.summary = []
        self.rows_saved = 0
        self.plan = {}
        self.portable_rows = {}
        self.erp_ids = {}
        self.replay = None
        self.external_records = {}
        self.pending_write = False

    def session(self):
        if self.job.cancel_requested:
            raise RunStopped("Stopped on request. Saved ERP records and checkpointed rows remain available.")
        session = apm_auth.get_session(self.token)
        if session is None:
            raise RunStopped("APM connection expired. Reconnect to the same target before retrying.")
        if hasattr(self, "cache"):
            scope = RunScope.from_session(self.request.profile.id, self.job.id, session)
            if scope != self.cache.scope:
                raise RunStopped("The APM context changed; start a new run for that target.")
        return session

    async def call(self, operation, *, query=None, body=None, save=False):
        session = self.session()
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                result = await client.request(
                    operation["method"], session.api_host.rstrip("/") + operation["path"],
                    headers={"Login": clean_header(session.header_text).encode("utf-8"), "accept": "application/json"},
                    params=query, json=body)
        except httpx.HTTPError as exc:
            if save:
                raise UnknownSave("The save response was lost. Reconcile this row with ERP before retrying.") from exc
            raise RegistryError("ERP lookup could not be reached; no new master will be created") from exc
        if result.status_code in (401, 403):
            raise RunStopped(f"APM returned HTTP {result.status_code}. Reconnect/check permissions before continuing.")
        if result.status_code >= 500 and save:
            raise UnknownSave(f"APM returned HTTP {result.status_code}; the save outcome needs reconciliation")
        try:
            parsed = result.json()
        except ValueError:
            if save:
                raise UnknownSave("APM returned an unreadable save response; reconcile before retrying") from None
            raise RegistryError("The lookup response was not JSON") from None
        error = business_error(parsed)
        if result.is_error or error:
            raise RegistryError(error or f"APM HTTP {result.status_code}")
        return parsed

    async def lookup(self, picker, fresh=False, include_inactive=False):
        key = ("lookup", picker["path"], json.dumps(picker["query"], sort_keys=True), bool(include_inactive))
        cached = None if fresh else self.cache.get(key)
        if cached is not None:
            return cached
        session = self.session()
        op = await self.registry.operation(picker["path"], session.api_host)
        query, body = dict(picker["query"]), {}
        paging = {}
        identity = {norm(k): v for k, v in session.header.items()}
        parameters = [(p["name"], dereference(op["spec"], p.get("schema", {})), p.get("required", False), p.get("in"))
                      for p in op["parameters"] if norm(p.get("name")) != "login"]
        parameters += [(k, dereference(op["spec"], v), k in op["schema"].get("required", []), "body")
                       for k, v in op["schema"].get("properties", {}).items()]
        for name, schema, required, where in parameters:
            dest = query if where == "query" else body
            if where not in ("query", "body"):
                if required:
                    raise RegistryError(f"Lookup requires an unsupported {where} parameter: {name}")
                continue
            if name in dest:
                dest[name] = coerce(dest[name], schema)
            elif "default" in schema:
                dest[name] = schema["default"]
            elif norm(name) in identity:
                dest[name] = coerce(identity[norm(name)], schema)
            elif norm(name) in {"firstnumber", "maxresult", "pagesize", "pagenumber", "skip", "take"}:
                dest[name] = {"firstnumber": 1, "maxresult": 500, "pagesize": 500,
                              "pagenumber": 1, "skip": 0, "take": 500}[norm(name)]
            elif required:
                raise RegistryError(f"Lookup requires '{name}'; its value is not defined by the picker or login")
            if norm(name) in {"firstnumber", "maxresult", "pagesize", "pagenumber", "skip", "take"} and name in dest:
                paging[norm(name)] = (dest, name)
        if body or op["request_required"]:
            validate_body(op, body)
        all_records, seen = [], set()
        for page in range(20):
            parsed = await self.call(op, query=query or None, body=body if op["method"] != "GET" else None)
            records = response_records(parsed, source=picker["path"])
            for record in records:
                rid = record_value(record, picker["id"], source=picker["path"])
                record_value(record, picker["display"], source=picker["path"])
                if rid in (None, "") or isinstance(rid, bool):
                    raise RegistryError("The picker returned an invalid ERP ID")
                if str(rid) in seen:
                    raise RegistryError("Lookup pagination repeated a record; refusing incomplete results")
                seen.add(str(rid))
                all_records.append(record)
            size_pair = next((paging[k] for k in ("maxresult", "pagesize", "take") if k in paging), None)
            size = size_pair[0][size_pair[1]] if size_pair else None
            if not records or size is None or int(size) < 0 or len(records) < int(size):
                break
            offset = next((paging[k] for k in ("firstnumber", "skip", "pagenumber") if k in paging), None)
            if offset is None:
                raise RegistryError("Lookup may be truncated; no supported page offset was declared")
            offset[0][offset[1]] += 1 if norm(offset[1]) == "pagenumber" else int(size)
        else:
            raise RegistryError("Lookup exceeds the 20-page limit; provide a narrower picker filter")
        # Only selectable active records are eligible; do not fall back to inactive rows.
        eligible = []
        for record in all_records:
            active = active_flags.find_field(list(record))
            if not include_inactive and active and active_flags.meaning(active, record[active]) is False:
                continue
            eligible.append(record)
        self.cache.put(key, eligible)
        return eligible

    async def checkpoint(self, result):
        meta = {"mode": self.request.profile.mode, "domain": self.request.domain,
                "subdomain": self.request.subdomain, "geography": self.request.geography,
                "connected_job_id": self.job.id, "target_context": self.context,
                "dependency_plan": self.plan or None,
                "replay_run_id": getattr(self.request, "replay_run_id", None),
                "checkpoint_run_id": self.storage["run_id"] if self.storage else None,
                "erp_first": True}
        saved = await run_store.save_run(self.request.profile.id, meta, [result] if result else [])
        if not saved.get("saved"):
            raise RunStopped("Cannot persist generation progress: " + str(saved.get("error")))
        for outcome in saved.get("screens", []):
            prior = next((s for s in self.summary if s.get("screen_key") == outcome.get("screen_key")), None)
            if prior:
                added = prior.get("rows_added", 0) + outcome.get("rows_added", 0)
                prior.update({k: v for k, v in outcome.items()
                              if v is not None or k not in {"version_no", "total_rows"}})
                prior["rows_added"] = added
            else:
                self.summary.append(outcome)
        self.rows_saved += saved.get("rows_saved", 0)
        self.storage = {**saved, "screens": list(self.summary), "rows_saved": self.rows_saved}
        self.job.storage = self.storage
        return await run_store.connected_rows(self.request.profile.id, saved["run_id"], result.screen_id) if result else []

    async def read_saved(self, sid, rid):
        """Read authoritative values by ID. Never fill gaps with generated guesses."""
        ctx, node = self.contexts[sid], self.plan["screens"][sid]
        op, id_field = await self.registry.read_operation(node["save_path"], self.session().api_host)
        query = {id_field: rid}
        for p in op["parameters"]:
            if p.get("in") != "query" or p["name"] == id_field:
                continue
            values = {norm(k): v for k, v in self.session().header.items()}
            if norm(p["name"]) in values:
                query[p["name"]] = values[norm(p["name"])]
            elif "default" in p.get("schema", {}):
                query[p["name"]] = p["schema"]["default"]
            elif p.get("required"):
                raise RegistryError(f"Get service requires unmapped parameter {p['name']}")
        record = response_record(await self.call(op, query=query), id_field, rid)
        names = {f["field_name"] for f in ctx["fields"]} | set(self.operations[sid]["schema"].get("properties", {}))
        names.add(id_field)
        canonical = {}
        for name in names:
            matches = [v for k, v in record.items() if norm(k) == norm(name)]
            if len(matches) > 1:
                raise RegistryError(f"Read-back contains ambiguous field {name}")
            if matches:
                canonical[name] = matches[0]
        # Some Get DTOs omit lookup display labels. Resolve them only from the
        # actual returned FK, never from the generated row or a guessed name.
        for linked, binding in node["bindings"].items():
            rid_value = canonical.get(linked)
            parents = self.portable_rows.get(binding["screen_id"], [])
            matches = [p for p in parents if str(self.erp_ids.get((binding["screen_id"], p["key"]))) == str(rid_value)]
            if len(matches) == 1:
                for display, source in binding["display_fields"].items():
                    if source in matches[0]["row"]:
                        canonical.setdefault(display, matches[0]["row"][source])
        for linked, binding in node["external"].items():
            picker, records = self.external_records[(sid, linked)]
            matches = [r for r in records if str(record_value(r, picker["id"], source=picker["path"])) == str(canonical.get(linked))]
            if len(matches) == 1:
                for display, column in binding["display_fields"].items():
                    canonical.setdefault(display, record_value(matches[0], column, source=picker["path"]))
        # Optional SQL reads only enrich explicitly mapped own-table columns.
        # The Get call above proves the user is permitted to read this record.
        tables = {str(f.get("db_table")) for f in ctx["fields"] if f.get("db_table")
                  and self.owners.get(str(f["db_table"]).upper()) == sid}
        if target_sql_settings(self.session()) and len(tables) == 1:
            table = next(iter(tables))
            columns = {f["field_name"]: f["db_column"] for f in ctx["fields"]
                       if f.get("db_table") == table and f.get("db_column")}
            if columns:
                sql_row = await read_target_sql_record(self.session(), table, columns, rid)
                # Do not silently merge different snapshots from ERP/API and SQL.
                for name, value in sql_row.items():
                    if name in canonical and canonical[name] != value:
                        raise RegistryError(f"{name}: API and SQL values disagree; review the mapping or concurrent ERP changes")
                canonical.update(sql_row)
        if not canonical:
            raise RegistryError("ERP read-back has no mapped business fields")
        return canonical

    async def locate_saved(self, sid, ctx, node, row):
        """The ID of the record just saved when the Save answer has none: first in the target TABLE PIE names (searched by the
        record's own code/name), then, where PIE has no table, through the screen's own picker."""
        key = sql_key(ctx["fields"], row, {"id": node.get("id_field")}, sid, self.owners)
        if key and target_sql_settings(self.session()):
            try:
                found = await find_target_sql_record(self.session(), key[0], key[1])
            except ValueError as exc:
                raise RegistryError(str(exc)) from exc
            if found:
                return found["id"]
        if not getattr(self.registry, "pickers", None):
            await self.registry.load_pickers()
        picker = self.registry.screen_picker(node["save_path"])
        record = match_record(await self.lookup(picker, fresh=True, include_inactive=True), row, ctx["fields"], picker, sid, self.owners)
        return record_value(record, picker["id"], source=picker["path"]) if record is not None else None

    async def reuse_confirmed(self, sid, result, key):
        if self.replay:
            return False
        rows = await run_store.confirmed_screen_rows(self.request.profile.id, sid, self.context)
        if not rows:
            return False
        parents = []
        for row in rows:
            manifest = row["replay_manifest"]
            for linked, binding in self.plan["screens"][sid]["bindings"].items():
                reference = manifest.get("links", {}).get(linked, {})
                available = self.portable_rows.get(binding["screen_id"], [])
                if reference.get("screen_id") != binding["screen_id"] or not any(
                        p["key"] == reference.get("key") for p in available):
                    raise RegistryError(f"{result.screen}: stored parent references no longer match the selected dependency versions; reconcile before reuse")
            actual = await self.read_saved(sid, row["erp_id"])
            if actual != row["data"]:
                raise RegistryError(f"{result.screen}: stored ERP record changed; reconcile this profile before reusing it")
            parents.append({"key": manifest["key"], "row": actual})
            self.erp_ids[(sid, manifest["key"])] = row["erp_id"]
        result.rows = [p["row"] for p in parents]
        result.row_manifest = [r["replay_manifest"] for r in rows]
        result.push_results = [{"row_id": r["id"], "erp_id": r["erp_id"], "status": "saved"} for r in rows]
        result.row_count, result.reused = len(rows), True
        result.reused_from_version = rows[0]["version_no"]
        await self.checkpoint(result)
        self.portable_rows[sid] = parents
        self.done.add(sid)
        self.job.log.info("Reusing confirmed profile records after ERP read-back.", result.screen)
        self.job.add_result(key, result.model_dump(), status="reused", row_count=len(rows))
        return True

    async def parent_context(self, sid):
        if sid not in self.contexts:
            if len(self.contexts) >= relationship_planner.MAX_AUTO_PARENTS + self.selected_count:
                raise RegistryError("Dependency expansion limit reached; include the required screens explicitly")
            feature = ResolvedFeature(id=sid, name=sid, data_templates=[sid])
            resolved = await self.resolve([feature])
            if len(resolved) != 1 or not resolved[0].get("ok"):
                raise RegistryError(f"Cannot resolve parent screen {sid}")
            self.contexts[sid] = resolved[0]
        return self.contexts[sid]

    @staticmethod
    def parent_display(field, parent):
        """Resolve a display column from PIE's database mapping, never from a guessed ID."""
        column = norm(field.get("fk_column"))
        matches = [f["field_name"] for f in parent["fields"]
                   if column and column in {norm(f.get("db_column")), norm(f["field_name"])} and not f.get("primary_key")]
        if not column:
            role = "Code" if norm(field["field_name"]).endswith("code") else "Name"
            expected = norm(parent["screen_name"] + role)
            matches = [f["field_name"] for f in parent["fields"] if norm(f["field_name"]) == expected]
            if not matches:
                # A shared master can expose the same display field on both
                # screens (Skill.DomainName -> Skill Domain.DomainName).
                matches = [f["field_name"] for f in parent["fields"]
                           if norm(f["field_name"]) == norm(field["field_name"]) and not f.get("primary_key")]
        if len(matches) != 1:
            raise RegistryError(f"{field['field_name']}: PIE must identify its display column on {parent['screen_name']}")
        return matches[0]

    @staticmethod
    def external_key(records, picker):
        """Choose a portable, unique business key; never persist an ERP row ID."""
        columns = [c for c in picker["columns"] if norm(c).endswith("code")]
        columns.append(picker["display"])
        for column in dict.fromkeys(columns):
            values = [str(record_value(r, column, source=picker["path"])).strip().casefold() for r in records]
            if all(values) and len(values) == len(set(values)):
                return column
        raise RegistryError(f"{picker['source']}: ERP lookup has no unique portable code/display value")

    async def plan_fresh(self, contexts):
        """Resolve every dependency and Swagger contract before the first ERP write."""
        order, nodes, visiting = [], {}, []
        self.operations = {}

        async def visit(ctx):
            sid = str(ctx["screen_id"]).upper()
            if sid in nodes:
                return
            if sid in visiting:
                raise RegistryError("Required dependency cycle: " + " -> ".join(visiting + [sid]) +
                                    ". Define the ERP creation sequence before generating.")
            visiting.append(sid)
            path = self.registry.save_path(ctx["screen_name"], ctx["module"])
            op = await self.registry.operation(path, self.session().api_host, save=True)
            self.operations[sid] = op
            props = op["schema"].get("properties", {})
            required = {norm(n) for n in op["schema"].get("required", [])}
            own_id = norm(path.split("/")[-2] + "Id")
            own_ids = {own_id} | {norm(f["field_name"]) for f in ctx["fields"] if f.get("primary_key")}
            login = self.session().header
            audit, _ = system_values(login)
            identity = {norm(k): v for k, v in {**login, **audit}.items() if v is not None}
            session_keys = {n for n in props if norm(n) != own_id and norm(n) in identity
                            and (norm(n).endswith("id") or norm(n) in {norm(k) for k in audit})}
            omitted = {f["field_name"] for f in ctx["fields"] if f.get("primary_key") or norm(f["field_name"]) == own_id}
            omitted.update(n for n in props if norm(n) == own_id)
            omitted.update(session_keys)
            bindings, external = {}, {}
            for field in ctx["fields"]:
                name = field["field_name"]
                if name in omitted:
                    continue
                table = str(field.get("fk_table") or "").upper()
                if not table and not field.get("lookup_source"):
                    continue
                if not table and (field.get("options") or field.get("allowed_values")):
                    continue
                parent_id = self.owners.get(table)
                linked = field.get("link_field") or (name if norm(name).endswith("id") else None)
                picker = None
                if not parent_id and field.get("lookup_source") and linked and linked in props:
                    if not getattr(self.registry, "pickers", None):
                        await self.registry.load_pickers()
                    picker = self.registry.picker(field)
                    picker_parts = picker["path"].strip("/").split("/")
                    controller = picker_parts[1] if len(picker_parts) > 1 else ""
                    if controller:
                        parent_id = self.owners.get(("M" + controller).upper())
                    if controller and norm(controller) == norm(path.split("/")[-2]) and norm(linked) in own_ids:
                        # A screen's own Code/Name picker allows adding a new
                        # record. It cannot supply its ID before the first save.
                        continue
                if norm(linked) in {norm(n) for n in session_keys}:
                    if norm(name) in required and norm(name) not in identity and name != linked:
                        raise RegistryError(f"{name}: required display value for a login-owned ID needs explicit context mapping")
                    omitted.add(name)
                    continue
                own_table = self.owners.get(str(field.get("db_table") or "").upper()) == sid
                if parent_id == sid and (norm(linked) in own_ids or own_table or norm(name) in {
                        norm(ctx["screen_name"] + "Code"), norm(ctx["screen_name"] + "Name")}):
                    continue
                mandatory = bool(field.get("required") or norm(linked) in required or norm(name) in required)
                if not parent_id and field.get("lookup_source") and linked and linked in props:
                    if picker is None:
                        if not getattr(self.registry, "pickers", None):
                            await self.registry.load_pickers()
                        picker = self.registry.picker(field)
                    records = await self.lookup(picker)
                    if not records:
                        if mandatory:
                            raise RegistryError(f"{name}: ERP-managed lookup {picker['path']} has no selectable records")
                        omitted.update({name, linked})
                        continue
                    identity = self.external_key(records, picker)
                    entry = external.setdefault(linked, {"path": picker["path"], "key_field": identity,
                                                         "display_fields": {}})
                    if entry["path"] != picker["path"] or entry["key_field"] != identity:
                        raise RegistryError(f"{linked}: lookup fields disagree about their ERP source")
                    entry["display_fields"][name] = picker["display"]
                    self.external_records[(sid, linked)] = (picker, records)
                    continue
                if not linked or not parent_id:
                    if mandatory:
                        raise RegistryError(f"{ctx['screen_name']}.{name}: missing explicit parent screen/linked ID in PIE")
                    omitted.update(n for n in (name, linked) if n)
                    self.job.log.warning(f"{name}: optional relationship has no master mapping; omitted.", ctx["screen_name"])
                    continue
                if linked not in props:
                    raise RegistryError(f"{ctx['screen_name']}.{linked}: linked ID is absent from the Swagger Save body")
                if parent_id in visiting and not mandatory:
                    omitted.update({name, linked})
                    self.job.log.warning(f"{name}: optional circular relationship omitted for initial creation.", ctx["screen_name"])
                    continue
                if parent_id not in self.selected and not self.request.auto_add_parents and not self.replay:
                    raise RegistryError(f"{name}: select parent {parent_id} or enable automatic dependencies")
                parent = await self.parent_context(parent_id)
                display = None if name == linked else self.parent_display(field, parent)
                entry = bindings.setdefault(linked, {"screen_id": parent_id, "display_fields": {}})
                if entry["screen_id"] != parent_id:
                    raise RegistryError(f"{linked}: fields reference different master screens")
                if display:
                    entry["display_fields"][name] = display
                await visit(parent)
            # A shared ID cannot be both omitted and populated through another field.
            for linked, binding in bindings.items():
                if linked in omitted:
                    raise RegistryError(f"{ctx['screen_name']}.{linked}: inconsistent optional/required relationship metadata")
            for linked in external:
                if linked in omitted or linked in bindings:
                    raise RegistryError(f"{ctx['screen_name']}.{linked}: conflicting lookup metadata")
            nodes[sid] = {"save_path": path, "bindings": bindings, "omitted": sorted(omitted),
                          "session_fields": sorted(session_keys), "external": external}
            order.append(sid)
            visiting.pop()

        for ctx in contexts:
            if not ctx.get("ok"):
                raise RegistryError(ctx.get("error") or "Cannot resolve selected screen")
            await visit(ctx)
        self.plan = {"version": 1, "roots": [str(c["screen_id"]).upper() for c in contexts], "order": order, "screens": nodes}

    def validate_replay_values(self):
        """Validate all stored values before writes; real linked IDs are validated after saves."""
        for sid in self.plan["order"]:
            node, op = self.plan["screens"][sid], self.operations[sid]
            schema = {**op["schema"], "required": [n for n in op["schema"].get("required", [])
                                                      if n not in node["bindings"] and n not in node["external"]]}
            own_id = norm(node.get("id_field") or node["save_path"].split("/")[-2] + "Id")
            fields = self.contexts[sid]["fields"] + [{"field_name": n, "primary_key": True}
                                                    for n in schema.get("properties", {}) if norm(n) == own_id]
            for row in self.replay["screens"][sid]["rows"]:
                build_body({**op, "schema": schema}, row, fields, self.session().header, {},
                           set(node["omitted"]) | set(node["bindings"]) | set(node["external"]))

    async def save_fresh_screen(self, sid):
        ctx, node = self.contexts[sid], self.plan["screens"][sid]
        op = self.operations[sid]
        key = self.job.add_screen(screen=ctx["screen_name"], screen_id=sid, auto_added=sid not in self.selected)
        result = ScreenResult(status="ok", screen=ctx["screen_name"], screen_id=sid,
                              feature_id=ctx["feature"].id, feature_name=ctx["feature"].name,
                              module=ctx["apm_module"], kms_module=ctx["module"], fields=ctx["fields"],
                              fields_source=ctx["fields_source"], resolved_via=ctx["resolved_via"],
                              auto_added=sid not in self.selected, execution_mode="connected", apm_ready=True,
                              target_database=self.context["database"])
        try:
            if await self.reuse_confirmed(sid, result, key):
                return
            omitted, bindings, external = set(node["omitted"]), node["bindings"], node["external"]
            dependency_names = set(bindings) | set(external)
            pools = {}
            for linked, binding in bindings.items():
                parents = self.portable_rows.get(binding["screen_id"], [])
                if not parents:
                    raise RegistryError(f"{linked}: parent has no saved rows")
                dependency_names.update(binding["display_fields"])
                for display, source in binding["display_fields"].items():
                    pools[display] = list(dict.fromkeys(str(p["row"][source]) for p in parents))
            for linked, binding in external.items():
                picker, records = self.external_records[(sid, linked)]
                for display, column in binding["display_fields"].items():
                    pools[display] = list(dict.fromkeys(str(record_value(r, column, source=picker["path"]))
                                                       for r in records))
            self.job.start_screen(key, ctx["feature"].row_count or self.request.row_count)
            dependency_display_names = sorted(set(dependency_names) - set(bindings) - set(external))

            async def prepare(rows, manifests, from_stored):
                bodies, ids_for_row = [], []
                for index, (row, manifest) in enumerate(zip(rows, manifests)):
                    if self.replay and set(manifest["links"]) != set(bindings):
                        raise RegistryError("Stored relationships differ from the current screen contract")
                    if self.replay and set(manifest.get("external", {})) != set(external):
                        raise RegistryError("Stored ERP lookup references differ from the current screen contract")
                    ids = {}
                    for linked, binding in bindings.items():
                        parent_sid = binding["screen_id"]
                        parents = self.portable_rows[parent_sid]
                        if self.replay:
                            ref = manifest["links"][linked]
                            matches = [p for p in parents if p["key"] == ref["key"] and ref["screen_id"] == parent_sid]
                            if len(matches) != 1:
                                raise RegistryError(f"{linked}: stored parent reference is missing or ambiguous")
                            parent = matches[0]
                        elif from_stored:
                            wanted = {display: str(row.get(display, "")).strip().casefold() for display in binding["display_fields"]}
                            matches = [p for p in parents if wanted and all(
                                str(p["row"].get(src, "")).strip().casefold() == wanted[display]
                                for display, src in binding["display_fields"].items())]
                            if not matches:
                                raise RegistryError(f"{linked}: stored value {wanted} is not a row of the parent screen")
                            parent = matches[0]
                            manifest["links"][linked] = {"screen_id": parent_sid, "key": parent["key"]}
                        else:
                            parent = parents[index % len(parents)]
                            manifest["links"][linked] = {"screen_id": parent_sid, "key": parent["key"]}
                        ids[linked] = self.erp_ids[(parent_sid, parent["key"])]
                        for display, source in binding["display_fields"].items():
                            if source not in parent["row"] or parent["row"][source] in (None, ""):
                                raise RegistryError(f"{display}: parent display value {source} is missing")
                            row[display] = parent["row"][source]
                    for linked, binding in external.items():
                        picker, records = self.external_records[(sid, linked)]
                        if self.replay:
                            ref = manifest["external"][linked]
                            if ref.get("field") != binding["key_field"]:
                                raise RegistryError(f"{linked}: stored lookup key no longer matches the picker")
                            matches = [r for r in records if str(record_value(r, ref["field"], source=picker["path"])).strip().casefold()
                                       == str(ref.get("value", "")).strip().casefold()]
                        else:
                            matches = [r for r in records if all(
                                str(record_value(r, column, source=picker["path"])).strip().casefold()
                                == str(row.get(display, "")).strip().casefold()
                                for display, column in binding["display_fields"].items())]
                        if len(matches) != 1:
                            raise RegistryError(f"{linked}: select one ERP-managed record; lookup value is missing or ambiguous")
                        record = matches[0]
                        for display, column in binding["display_fields"].items():
                            value = record_value(record, column, source=picker["path"])
                            field = next((f for f in ctx["fields"] if f["field_name"] == display), {})
                            if target_sql_settings(self.session()) and field.get("fk_table") and field.get("fk_column"):
                                sql_key = ("sql", field["fk_table"], field["fk_column"], display,
                                           str(record_value(record, picker["id"], source=picker["path"])))
                                confirmed = self.cache.get(sql_key)
                                if confirmed is None:
                                    confirmed = await read_target_sql_record(
                                        self.session(), field["fk_table"], {display: field["fk_column"]},
                                        record_value(record, picker["id"], source=picker["path"]))
                                    self.cache.put(sql_key, confirmed)
                                if confirmed[display] != value:
                                    raise RegistryError(f"{display}: SQL value disagrees with the ERP picker; refresh/review its mapping")
                                value = confirmed[display]
                            if self.replay and str(row.get(display, "")).strip().casefold() != str(value).strip().casefold():
                                raise RegistryError(f"{display}: stored value changed in the ERP-managed lookup")
                            row[display] = value
                        ids[linked] = record_value(record, picker["id"], source=picker["path"])
                        if not self.replay:
                            manifest.setdefault("external", {})[linked] = {
                                "field": binding["key_field"],
                                "value": record_value(record, binding["key_field"], source=picker["path"])}
                    # Durable data uses local links. Target IDs exist only in this push's body/map.
                    for name in omitted | set(bindings) | set(external):
                        row.pop(name, None)
                    own_id = norm(node.get("id_field") or node["save_path"].split("/")[-2] + "Id")
                    body_fields = ctx["fields"] + [{"field_name": n, "primary_key": True}
                                                   for n in op["schema"].get("properties", {}) if norm(n) == own_id]
                    bodies.append(build_body(op, row, body_fields, self.session().header, ids, omitted))
                    ids_for_row.append(dict(ids))
                return bodies, ids_for_row

            rows = manifests = bodies = ids_for_row = None
            if self.replay:
                source = self.replay["screens"][sid]
                rows = copy.deepcopy(source["rows"])
                manifests = copy.deepcopy(source["row_manifest"])
                self.job.log.info("Replaying stored values with new target IDs.", ctx["screen_name"])
                bodies, ids_for_row = await prepare(rows, manifests, False)
            else:
                # The profile database comes first: stored rows not yet in this target are pushed as they are.
                stored = await stored_push.pending_rows(self.request.profile.id, sid, self.context)
                if stored["rows"]:
                    try:
                        rows = [copy.deepcopy(r) for r in stored["rows"]]
                        manifests = [{"key": str(uuid4()), "links": {}} for _ in rows]
                        bodies, ids_for_row = await prepare(rows, manifests, True)
                        self.job.log.info(f"Pushing {len(rows)} stored row(s) from the profile database.", ctx["screen_name"])
                    except (RegistryError, ValueError, KeyError) as exc:
                        self.job.log.warning(f"Stored rows were rejected ({exc}); generating new rows.", ctx["screen_name"])
                        rows = None
                if rows is None:
                    fields = [f for f in ctx["fields"] if f["field_name"] not in omitted | dependency_names
                              or any(f["field_name"] in b["display_fields"] for b in external.values())]
                    rows = await self.generate(ctx, fields, pools, op, [], {"columns": []})
                    manifests = [{"key": str(uuid4()), "links": {}} for _ in rows]
                    if not rows:
                        raise RegistryError("No rows available for this screen")
                    bodies, ids_for_row = await prepare(rows, manifests, False)
            if not rows:
                raise RegistryError("No rows available for this screen")
            saved_rows = []
            for index, (row, body, manifest) in enumerate(zip(rows, bodies, manifests)):
                self.session()
                await run_store.write_intent(self.request.profile.id, self.storage["run_id"], sid, manifest["key"])
                # Keep what reconcile needs if the answer is lost or the ID cannot be matched afterwards.
                await reconcile.record_pending(
                    self.request.profile.id, self.storage["run_id"], sid, manifest, row, ctx, node,
                    ids_for_row[index], dependency_display_names)
                self.pending_write = True
                try:
                    response = await self.call(op, body=body, save=True)
                except Exception as exc:
                    raise RunStopped("ERP save was not confirmed; reconcile this run before retrying. " + str(exc)) from exc
                self.cache.put(("save", sid, manifest["key"]), response)
                id_stem = norm(node.get("id_field") or node["save_path"].split("/")[-2] + "Id")[:-2]
                rid = extract_saved_id(response, id_stem)
                if rid is None:
                    try:
                        rid = await self.locate_saved(sid, ctx, node, row)
                    except RegistryError as exc:
                        raise RegistryError(f"{exc}. The row was already saved in the ERP; call POST /apm/reconcile for this profile to adopt it.") from exc
                    if rid is None:
                        raise RegistryError("ERP saved the row but its ID is unavailable; call POST /apm/reconcile for this profile before retrying")
                if rid in (None, "") or isinstance(rid, bool):
                    raise RegistryError("ERP saved the row but returned an invalid ID")
                try:
                    if self.pending_write:
                        await run_store.write_intent(self.request.profile.id, self.storage["run_id"], sid, manifest["key"], rid)
                    actual = await self.read_saved(sid, rid)
                    for linked in set(bindings) | set(external):
                        if str(actual.get(linked)) != str(body.get(linked)):
                            raise RegistryError(f"{linked}: ERP read-back does not confirm the planned parent ID")
                    receipt = {"index": index, "status": "saved", "erp_id": rid}
                    one = result.model_copy(deep=True)
                    one.rows, one.row_count, one.row_manifest, one.push_results = [actual], 1, [manifest], [receipt]
                    stored = await self.checkpoint(one)
                except Exception as exc:
                    raise RunStopped("ERP accepted the row, but local confirmation failed. Reconcile before retrying. " + str(exc)) from exc
                self.pending_write = False
                receipt["row_id"] = stored[-1]["id"]
                result.rows.append(actual)
                result.row_manifest.append(manifest)
                result.push_results.append(receipt)
                result.row_count = len(result.rows)
                self.erp_ids[(sid, manifest["key"])] = rid
                saved_rows.append({"key": manifest["key"], "row": actual})
                self.cache.invalidate_lookups()
            self.portable_rows[sid] = saved_rows
            self.done.add(sid)
            self.job.add_result(key, result.model_dump(), status="done", row_count=result.row_count)
        except Exception as exc:
            self.failed[sid] = str(exc)
            result.status, result.message = "error", str(exc)
            self.job.log.error(str(exc), ctx["screen_name"])
            self.job.add_result(key, result.model_dump(), status="failed", row_count=result.row_count, message=str(exc))
            failed = result.model_copy(deep=True)
            failed.rows, failed.row_manifest, failed.push_results, failed.row_count = [], [], [], 0
            await self.checkpoint(failed)
            if self.pending_write:
                raise RunStopped("An ERP write needs reconciliation before continuing: " + str(exc)) from exc
            raise

    async def ensure(self, ctx, via=None):
        sid = str(ctx.get("screen_id") or "").upper()
        if not sid:
            raise RegistryError("Connected generation requires a PIE screen ID")
        if sid in self.failed:
            raise RegistryError(f"Dependency {ctx['screen_name']} failed: {self.failed[sid]}")
        if sid in self.done:
            return
        if sid in self.stack:
            raise RegistryError("Circular dependency: " + " -> ".join(self.stack + [sid]) +
                                ". No eligible ERP parent exists; the ERP creation sequence must be defined.")
        if sid not in self.keys:
            self.keys[sid] = self.job.add_screen(screen=ctx["screen_name"], screen_id=sid,
                                               auto_added=sid not in self.selected)
        key = self.keys[sid]
        self.stack.append(sid)
        result = ScreenResult(status="ok", screen=ctx["screen_name"], screen_id=sid,
                              feature_id=ctx["feature"].id, feature_name=ctx["feature"].name,
                              module=ctx["apm_module"], kms_module=ctx["module"], fields=ctx["fields"],
                              fields_source=ctx["fields_source"], resolved_via=ctx["resolved_via"],
                              auto_added=sid not in self.selected, execution_mode="connected",
                              target_database=self.context["database"])
        checkpointed = False
        try:
            save_path = self.registry.save_path(ctx["screen_name"], ctx["module"], via["path"] if via else None)
            picker = self.registry.screen_picker(save_path)
            existing = await self.lookup(picker)
            operation = await self.registry.operation(save_path, self.session().api_host, save=True)
            result.apm_ready = True
            pools, links, omitted = {}, {}, set()
            for field in ctx["fields"]:
                name = field["field_name"]
                table = str(field.get("fk_table") or "").upper()
                owner = self.owners.get(table)
                if field.get("primary_key"):
                    omitted.add(name)
                    continue
                if not field.get("lookup_source") and not table:
                    continue
                # Own code/name pickers select existing rows in the ERP form, not parents.
                if owner == sid and norm(field.get("link_field")) in {norm(f["field_name"]) for f in ctx["fields"] if f.get("primary_key")}:
                    continue
                if owner == sid and norm(name) in {norm(ctx["screen_name"]) + "code", norm(ctx["screen_name"]) + "name"}:
                    continue
                if not field.get("link_field"):
                    if field.get("required"):
                        raise RegistryError(f"{name}: lookup has no explicit linked ID field")
                    omitted.add(name)
                    continue
                lookup = self.registry.picker(field)
                records = await self.lookup(lookup)
                if not records and field.get("required"):
                    if not self.request.auto_add_parents:
                        raise RegistryError(f"{name}: no ERP records and automatic parent creation is off")
                    if not owner:
                        raise RegistryError(f"{name}: PIE does not identify its master screen")
                    self.job.log.info(f"{ctx['screen_name']} needs {owner}; creating its missing ERP master first.")
                    await self.ensure(await self.parent_context(owner), via=lookup)
                    records = await self.lookup(lookup, fresh=True)
                if not records:
                    if field.get("required"):
                        raise RegistryError(f"{name}: no eligible ERP records after creating its master")
                    omitted.update({name, field["link_field"]})
                    self.job.log.info(f"{name}: optional lookup has no eligible records and will be omitted.", ctx["screen_name"])
                    continue
                pools[name] = list(dict.fromkeys(str(record_value(r, lookup["display"], source=lookup["path"])) for r in records))[:100]
                links[name] = (field, lookup, records)
            # Code and Name linked to the same ID must describe one record.
            # Generate one display value, then derive the others from that ID.
            representatives, derived = {}, set()
            for name, (field, _, _) in links.items():
                linked = field["link_field"]
                if linked in representatives:
                    derived.add(name)
                else:
                    representatives[linked] = name
            generation_fields = [f for f in ctx["fields"] if f["field_name"] not in omitted | derived]
            self.job.start_screen(key, ctx["feature"].row_count or self.request.row_count)
            self.job.log.info("Generating with verified ERP picker values.", ctx["screen_name"])
            rows = await self.generate(ctx, generation_fields, pools, operation, existing, picker)
            self.session()
            if not rows:
                raise RegistryError("Generation produced no rows")
            prepared = []
            for row in rows:
                ids = {}
                for name, (field, lookup, records) in links.items():
                    linked = field["link_field"]
                    value = row.get(name)
                    candidates = ([r for r in records if record_value(r, lookup["id"], source=lookup["path"]) == ids[linked]]
                                  if linked in ids else
                                  [r for r in records if str(record_value(r, lookup["display"], source=lookup["path"])).strip().casefold() == str(value).strip().casefold()])
                    if len(candidates) != 1:
                        raise RegistryError(f"{name}={value}: no unique eligible ERP record; choose a specific record")
                    record = candidates[0]
                    row[name] = record_value(record, lookup["display"], source=lookup["path"])
                    real_id = record_value(record, lookup["id"], source=lookup["path"])
                    if linked in ids and ids[linked] != real_id:
                        raise RegistryError(f"Fields sharing {linked} selected different ERP records")
                    ids[linked] = real_id
                for name in omitted:
                    row.pop(name, None)
                row.update(ids)
                prepared.append(build_body(operation, row, ctx["fields"], self.session().header, ids, omitted))
            result.rows, result.row_count = rows, len(rows)
            stored = await self.checkpoint(result)
            checkpointed = True
            if len(stored) != len(rows):
                raise RunStopped("Checkpoint row count differs from generated data; no rows will be pushed")
            for index, (row, body, stored_row) in enumerate(zip(rows, prepared, stored)):
                self.session()
                row_id = stored_row["id"]
                # Refresh immediately before a write. A previous run or another user may have saved it.
                current = await self.lookup(picker, fresh=True)
                record = match_record(current, row, ctx["fields"], picker, sid, self.owners)
                if record is not None:
                    await run_store.connected_push_state(self.request.profile.id, row_id, "saved", self.context)
                    result.push_results.append({"index": index, "row_id": row_id, "status": "saved", "reused": True})
                    self.job.log.info(f"Row {index + 1}: existing ERP record reused.", ctx["screen_name"])
                    continue
                await run_store.connected_push_state(self.request.profile.id, row_id, "pending", self.context)
                try:
                    response = await self.call(operation, body=body, save=True)
                except (UnknownSave, RunStopped) as exc:
                    await run_store.connected_push_state(self.request.profile.id, row_id, "unknown", self.context, str(exc))
                    result.push_results.append({"index": index, "row_id": row_id, "status": "unknown", "message": str(exc)})
                    raise
                except RegistryError as exc:
                    await run_store.connected_push_state(self.request.profile.id, row_id, "failed", self.context, str(exc))
                    result.push_results.append({"index": index, "row_id": row_id, "status": "failed", "message": str(exc)})
                    raise
                self.cache.put(("save", sid, row_id), response)
                self.cache.invalidate_lookups()
                await run_store.connected_push_state(self.request.profile.id, row_id, "saved", self.context)
                result.push_results.append({"index": index, "row_id": row_id, "status": "saved"})
                rid = extract_saved_id(response, norm(save_path.split("/")[-2]))
                if rid is None:
                    found = match_record(await self.lookup(picker, fresh=True), row, ctx["fields"], picker, sid, self.owners)
                    if found is None:
                        raise RegistryError("ERP accepted this row, but its ID is not available yet. Reconcile before continuing.")
                    rid = record_value(found, picker["id"], source=picker["path"])
                self.cache.put(("record", sid, row_id), {"id": rid, "row": row})
                self.job.log.info(f"Row {index + 1}: saved to {self.context['database']} and ERP ID resolved.", ctx["screen_name"])
            self.done.add(sid)
            self.job.add_result(key, result.model_dump(), status="done", row_count=len(rows))
        except Exception as exc:
            message = str(exc)
            self.failed[sid] = message
            result.status, result.message = "error", message
            self.job.log.error(message, ctx["screen_name"])
            self.job.add_result(key, result.model_dump(), status="failed", row_count=result.row_count, message=message)
            if not checkpointed:
                await self.checkpoint(result)
            raise
        finally:
            self.stack.pop()

    async def run(self, contexts):
        try:
            async with run_store.connected_profile_lock(self.request.profile.id):
                await read_target_sql_record(self.session(), None, None, None, verify_only=True)
                await reconcile.assert_clear(self.request.profile.id)
                await self._run_bound(contexts)
        except Exception as exc:
            self.job.fail(str(exc))
        finally:
            self.cache.clear()
            self.erp_ids.clear()

    async def _run_bound(self, contexts):
        self.selected = {str(c.get("screen_id") or "").upper() for c in contexts if c.get("ok")}
        self.selected_count = len(self.selected)
        self.contexts = {str(c.get("screen_id") or "").upper(): c for c in contexts if c.get("ok")}
        try:
            self.owners = await relationship_planner.table_owners()
            # Both policies share ERP-first persistence and the same dependency plan.
            if getattr(self.request, "replay_run_id", None):
                if getattr(self.request, "target_policy", "fresh") != "fresh":
                    raise RegistryError("Stored replay requires the fresh-target policy")
                self.replay = await run_store.replay_dataset(self.request.profile.id, self.request.replay_run_id)
                roots = self.replay["plan"]["roots"]
                self.selected, self.selected_count = set(roots), len(roots)
                contexts = [await self.parent_context(sid) for sid in roots]
            await self.plan_fresh(contexts)
            # Fail missing read-back contracts before saving any ERP records.
            for sid in self.plan["order"]:
                node = self.plan["screens"][sid]
                _, id_field = await self.registry.read_operation(node["save_path"], self.session().api_host)
                node["id_field"] = id_field
                node["omitted"] = sorted(set(node["omitted"]) | {id_field})
            if self.replay and self.plan != self.replay["plan"]:
                raise RegistryError("Screen dependencies changed since this stored run; review or generate a new dataset")
            if self.replay:
                self.validate_replay_values()
            self.job.log.info("Save order: " + " → ".join(self.contexts[s]["screen_name"] for s in self.plan["order"]))
            await self.checkpoint(None)
            self.job.set_phase("running")
            for ctx in [self.contexts[s] for s in self.plan["order"]]:
                if not ctx.get("ok"):
                    self.failed[ctx["screen_name"]] = ctx.get("error", "Screen resolution failed")
                    self.job.log.error(ctx.get("error", "Screen resolution failed"), ctx["screen_name"])
                    continue
                try:
                    await self.save_fresh_screen(str(ctx["screen_id"]).upper())
                except (RunStopped, UnknownSave):
                    raise
                except Exception:
                    # Dependencies fail their consumers. Unrelated selected screens can continue.
                    continue
            status = "partial" if self.failed and self.done else "failed" if self.failed else "completed"
            await run_store.finish_connected_run(self.request.profile.id, self.storage["run_id"], status, self.job.log.entries)
            self.storage["status"] = status
            if self.failed:
                self.job.fail(f"{len(self.failed)} screen(s) blocked or failed. Review the run log; successful saves were retained.")
            else:
                self.job.complete(self.storage)
        except Exception as exc:
            try:
                if self.storage:
                    await run_store.finish_connected_run(self.request.profile.id, self.storage["run_id"], "partial" if self.rows_saved or self.done else "failed", self.job.log.entries)
            except Exception:
                self.job.log.error("Could not finalize the database checkpoint; inspect persisted push states before retrying.")
            finally:
                self.job.fail(str(exc))
        finally:
            self.cache.clear()
            self.erp_ids.clear()