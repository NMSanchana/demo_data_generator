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
from service.apm_lookup import (RecordNotFound, discover_and_find, extract_saved_id, find_target_sql_record,
                                read_target_sql_record)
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


def role_values(fields, row, picker=None, own_screen=None, owners=None):
    """{field: value} of the record's own code/name/title fields (values cut to the field's max length): what identifies the
    record that was just pushed when PIE names no table for it."""
    own = _own_fields(fields, picker, own_screen, owners or {})
    out = {}
    for role in _ROLES:
        candidates = [f for f in own if norm(f["field_name"]).endswith(norm(role))
                      and row.get(f["field_name"]) not in (None, "")]
        if len(candidates) != 1:
            continue
        value = str(row[candidates[0]["field_name"]]).strip()
        try:
            limit = int(candidates[0].get("max_length") or 0)
        except (TypeError, ValueError):
            limit = 0
        out[candidates[0]["field_name"]] = value[:limit] if limit and len(value) > limit else value
    return out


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

    def own_columns(self, sid, ctx):
        """(table, {field: column}) of the screen's own table as PIE names it, or (None, {}) when PIE names none or several."""
        tables = {str(f.get("db_table")) for f in ctx["fields"] if f.get("db_table")
                  and self.owners.get(str(f["db_table"]).upper()) == sid}
        if len(tables) != 1:
            return None, {}
        table = next(iter(tables))
        return table, {f["field_name"]: f["db_column"] for f in ctx["fields"]
                       if f.get("db_table") == table and f.get("db_column")}

    async def locate_saved(self, sid, ctx, node, row):
        """The record just saved, read from the TARGET DATABASE by SQL (the Save answer is not trusted: Skill Domain returns no ID).
        Searched in the table PIE names, else in the closest matching table, by the record's own code/name.
        -> {"id", "values": {field: value}, "table"} or None when the target holds no such record."""
        session = self.session()
        picker = {"id": node.get("id_field")}
        key = sql_key(ctx["fields"], row, picker, sid, self.owners)
        if key:
            table, match = key
            columns = {f["field_name"]: f["db_column"] for f in ctx["fields"]
                       if f.get("db_table") == table and f.get("db_column")}
            try:
                found = await find_target_sql_record(session, table, match, columns)
            except ValueError as exc:
                raise RegistryError(str(exc)) from exc
            return {**found, "table": table} if found else None
        values = role_values(ctx["fields"], row, picker, sid, self.owners)
        if not values:
            raise RegistryError("Cannot identify the record's own code/name, so it cannot be found in the target database")
        try:
            return await discover_and_find(session, sid, ctx.get("screen_name") or sid, values,
                                           [f["field_name"] for f in ctx["fields"] if f["field_name"] not in values])
        except ValueError as exc:
            raise RegistryError(str(exc)) from exc

    async def confirm_pushed(self, sid, ctx, pushed):
        """A row the profile says is already in this target: read it from the target database by its ID (SQL). Returns the values
        held there ({} when PIE names no table: the ID kept with the row is trusted), or None when the record is gone from the
        target, so the row has to be pushed again."""
        table, columns = self.own_columns(sid, ctx)
        if not table or not columns:
            return {}
        try:
            return await read_target_sql_record(self.session(), table, columns, pushed["erp_id"])
        except RecordNotFound:
            return None
        except ValueError as exc:
            raise RegistryError(str(exc)) from exc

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
        hinted = [f["field_name"] for f in parent["fields"]
                  if field.get("parent_field") and f["field_name"] == field["parent_field"] and not f.get("primary_key")]
        if not column and len(hinted) == 1:
            return hinted[0]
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
                if not parent_id and field.get("parent_screen_id"):
                    # the screen's own Angular source names the parent (same parent the dependency planner used for Generate)
                    parent_id = str(field["parent_screen_id"]).upper()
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
                if parent_id not in self.selected and not self.request.auto_add_parents:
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
                    ids = {}
                    for linked, binding in bindings.items():
                        parent_sid = binding["screen_id"]
                        parents = self.portable_rows[parent_sid]
                        if from_stored:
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
                            if field.get("fk_table") and field.get("fk_column"):
                                lookup_key = ("sql", field["fk_table"], field["fk_column"], display,
                                              str(record_value(record, picker["id"], source=picker["path"])))
                                confirmed = self.cache.get(lookup_key)
                                if confirmed is None:
                                    try:
                                        confirmed = await read_target_sql_record(
                                            self.session(), field["fk_table"], {display: field["fk_column"]},
                                            record_value(record, picker["id"], source=picker["path"]))
                                        self.cache.put(lookup_key, confirmed)
                                    except ValueError:
                                        confirmed = None    # the picker value stands when the table cannot be read
                                if confirmed is not None:
                                    if confirmed[display] != value:
                                        raise RegistryError(f"{display}: SQL value disagrees with the ERP picker; refresh/review its mapping")
                                    value = confirmed[display]
                            row[display] = value
                        ids[linked] = record_value(record, picker["id"], source=picker["path"])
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

            profile_id = self.request.profile.id
            saved_rows = []

            # 1. Rows the profile already pushed to THIS target are read from the target database (SQL) so children can link to them.
            #    A row that is no longer in the target is pushed again. Nothing is searched in the target to decide anything else.
            stored = await stored_push.screen_rows(profile_id, sid, self.context)
            pending = list(stored["pending"])
            for done_row in stored["pushed"]:
                held = await self.confirm_pushed(sid, ctx, done_row)
                if held is None:
                    self.job.log.warning("A row marked as pushed is no longer in the target database; it is pushed again.", ctx["screen_name"])
                    pending.append({"id": done_row["id"], "data": done_row["data"]})
                    continue
                row_key = done_row["key"] or str(uuid4())
                actual = {**done_row["data"], **held}
                self.erp_ids[(sid, row_key)] = done_row["erp_id"]
                saved_rows.append({"key": row_key, "row": actual})
                result.push_results.append({"index": len(result.rows), "row_id": done_row["id"],
                                            "erp_id": done_row["erp_id"], "status": "saved"})
                result.rows.append(actual)
                result.row_manifest.append({"key": row_key, "links": {}})
            if saved_rows:
                result.row_count = len(result.rows)
                self.job.log.info(f"{len(saved_rows)} row(s) already pushed to this target (confirmed in the target database).", ctx["screen_name"])

            async def make_rows(count):
                """New rows for what is not stored (count=None: the screen's whole volume) or for stored rows that were rejected."""
                fields = [f for f in ctx["fields"] if f["field_name"] not in omitted | dependency_names
                          or any(f["field_name"] in b["display_fields"] for b in external.values())]
                made = await self.generate(ctx, fields, pools, op, [], {"columns": []})
                if count is not None:
                    made = made[:count]
                if not made or (count is not None and len(made) < count):
                    raise RegistryError("No rows available for this screen" if count is None else "Could not regenerate the rejected row(s)")
                new_manifests = [{"key": str(uuid4()), "links": {}} for _ in made]
                new_bodies, new_ids = await prepare(made, new_manifests, False)
                return made, new_manifests, new_bodies, new_ids

            # 2. Pending rows are pushed as stored. A stored row whose request cannot be built is regenerated (that row only).
            items, rejected = [], []        # items: (row, manifest, body, parent ids, stored row id or None, regenerated?)
            for stored_row in pending:
                row, manifest = copy.deepcopy(stored_row["data"]), {"key": str(uuid4()), "links": {}}
                try:
                    bodies, ids_list = await prepare([row], [manifest], True)
                except (RegistryError, ValueError, KeyError) as exc:
                    self.job.log.warning(f"A stored row was rejected ({exc}); it is regenerated.", ctx["screen_name"])
                    rejected.append(stored_row)
                    continue
                items.append((row, manifest, bodies[0], ids_list[0], stored_row["id"], False))
            if rejected:
                made, new_manifests, new_bodies, new_ids = await make_rows(len(rejected))
                for stored_row, row, manifest, body, ids in zip(rejected, made, new_manifests, new_bodies, new_ids):
                    items.append((row, manifest, body, ids, stored_row["id"], True))
            elif not stored["total"]:
                # nothing stored for this screen: generate it, then push it
                made, new_manifests, new_bodies, new_ids = await make_rows(None)
                items.extend((row, manifest, body, ids, None, False)
                             for row, manifest, body, ids in zip(made, new_manifests, new_bodies, new_ids))
            if not items and not saved_rows:
                raise RegistryError("No rows available for this screen")
            if items:
                self.job.log.info(f"Pushing {len(items)} row(s).", ctx["screen_name"])

            for row, manifest, body, ids, row_id, regenerated in items:
                self.session()
                await run_store.write_intent(profile_id, self.storage["run_id"], sid, manifest["key"])
                # Keep what reconcile needs if the answer is lost or the record cannot be found afterwards.
                await reconcile.record_pending(
                    profile_id, self.storage["run_id"], sid, manifest, row, ctx, node, ids, dependency_display_names, row_id)
                self.pending_write = True
                try:
                    response = await self.call(op, body=body, save=True)
                except Exception as exc:
                    raise RunStopped("ERP save was not confirmed; reconcile this run before retrying. " + str(exc)) from exc
                self.cache.put(("save", sid, manifest["key"]), response)
                # The Save answer is not trusted: the record is read from the target database by its code/name.
                try:
                    located = await self.locate_saved(sid, ctx, node, row)
                except RegistryError as exc:
                    raise RegistryError(f"{exc}. The row was already saved in the ERP; call POST /apm/reconcile for this profile to adopt it.") from exc
                id_stem = norm(node.get("id_field") or node["save_path"].split("/")[-2] + "Id")[:-2]
                rid = located["id"] if located else extract_saved_id(response, id_stem)
                if rid is None:
                    raise RegistryError("ERP saved the row but it was not found in the target database; call POST /apm/reconcile for this profile before retrying")
                if rid in (None, "") or isinstance(rid, bool):
                    raise RegistryError("ERP saved the row but returned an invalid ID")
                actual = {**row, **((located or {}).get("values") or {})}
                try:
                    await run_store.write_intent(profile_id, self.storage["run_id"], sid, manifest["key"], rid)
                    receipt = {"index": len(result.rows), "status": "saved", "erp_id": rid}
                    if row_id is None:
                        one = result.model_copy(deep=True)
                        one.rows, one.row_count, one.row_manifest, one.push_results = [actual], 1, [manifest], [receipt]
                        receipt["row_id"] = (await self.checkpoint(one))[-1]["id"]
                    else:
                        # the stored row itself is marked as pushed (and holds the regenerated values, if it was regenerated)
                        await stored_push.mark_saved(profile_id, row_id, rid, manifest, self.context, actual if regenerated else None)
                        await reconcile.clear(profile_id, self.storage["run_id"])
                        receipt["row_id"] = row_id
                except Exception as exc:
                    raise RunStopped("ERP accepted the row, but local confirmation failed. Reconcile before retrying. " + str(exc)) from exc
                self.pending_write = False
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
            if getattr(self.request, "replay_run_id", None):
                raise RegistryError("Replaying a stored run is no longer supported: generate, then use Push all")
            await self.plan_fresh(contexts)
            # The saved record's ID is read from the target database (PIE's primary key field, else <Screen>Id).
            for sid in self.plan["order"]:
                node = self.plan["screens"][sid]
                primary = [f["field_name"] for f in self.contexts[sid]["fields"] if f.get("primary_key")]
                id_field = primary[0] if len(primary) == 1 else None
                if not id_field:
                    try:   # the screen's own picker names its ID column (Skill Domain: DomainId)
                        id_field = self.registry.screen_picker(node["save_path"])["id"]
                    except Exception:  # noqa: BLE001 - falls back to <Screen>Id
                        id_field = node["save_path"].split("/")[-2] + "Id"
                node["id_field"] = id_field
                node["omitted"] = sorted(set(node["omitted"]) | {id_field})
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