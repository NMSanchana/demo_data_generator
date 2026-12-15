"""Explicit frontend service mappings and target-specific OpenAPI contracts.

Only index.csv modules are loaded (the older Maintenance export is excluded).
Picker definitions are read at the exported source commit and held in memory.
No fuzzy route selection, SQL lookup, or write operation is used for discovery.
"""

import asyncio
import base64
import csv
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlsplit

from service.apm_client import get_swagger_spec
from localedata.apm_modules import APM_MODULES


class RegistryError(ValueError):
    pass


def norm(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def dereference(spec, schema, seen=None):
    schema = dict(schema or {})
    seen = set(seen or ())
    ref = schema.pop("$ref", None)
    if ref:
        if not ref.startswith("#/") or ref in seen:
            raise RegistryError(f"Unsupported or recursive OpenAPI reference: {ref}")
        node = spec
        for part in ref[2:].split("/"):
            node = node.get(part.replace("~1", "/").replace("~0", "~"), {})
        if not node:
            raise RegistryError(f"Missing OpenAPI reference: {ref}")
        schema = {**dereference(spec, node, seen | {ref}), **schema}
    for part in schema.pop("allOf", []):
        expanded = dereference(spec, part, seen)
        schema["properties"] = {**schema.get("properties", {}), **expanded.get("properties", {})}
        schema["required"] = list(set(schema.get("required", [])) | set(expanded.get("required", [])))
        for key, value in expanded.items():
            if key not in ("properties", "required"):
                schema.setdefault(key, value)
    return schema


def _response_shape(value):
    """Only field names and JSON types; never include ERP response values."""
    if not isinstance(value, dict):
        return type(value).__name__
    fields = []
    collection_keys = {"body", "responseobject", "data", "result", "items", "records", "rows"}
    ordered = sorted(value.items(), key=lambda pair: norm(pair[0]) not in collection_keys)
    for key, item in ordered[:12]:
        name = key if isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,39}", key) else "<other-key>"
        kind = ("null" if item is None else "object" if isinstance(item, dict) else
                "array" if isinstance(item, list) else "string" if isinstance(item, str) else
                "boolean" if isinstance(item, bool) else "number" if isinstance(item, (int, float)) else "other")
        fields.append(f"{name}:{kind}")
    if len(value) > 12:
        fields.append(f"+{len(value) - 12} more fields")
    return "{" + ", ".join(fields) + "}"


def response_records(value, source=None):
    """Unwrap known ERP envelopes without guessing between conflicting collections."""
    shapes = []
    collection_keys = {"body", "responseobject", "data", "result", "items", "records", "rows"}

    def failure(message):
        where = f" from {source}" if source else ""
        detail = f"; response shape: {' -> '.join(shapes)[:600]}" if shapes else ""
        raise RegistryError(message + where + detail)

    def unwrap(node, depth):
        if depth >= 8:
            failure("The lookup response is nested too deeply")
        if isinstance(node, str):
            try:
                decoded = json.loads(node)
            except ValueError:
                failure("The lookup returned text instead of records")
            return unwrap(decoded, depth + 1)
        if isinstance(node, list):
            if not all(isinstance(x, dict) for x in node):
                failure("The lookup returned a non-record list")
            return node
        if not isinstance(node, dict):
            failure("The lookup returned no record collection")
        shapes.append(_response_shape(node))
        candidates = [(norm(k), v) for k, v in node.items() if norm(k) in collection_keys and v is not None]
        found = []
        for key, child in candidates:
            try:
                found.append((key, unwrap(child, depth + 1)))
            except RegistryError:
                continue
        if len(found) == 1:
            return found[0][1]
        # These two APM envelope fields may duplicate the same list. Never
        # choose between different lists, or between unrelated collection keys.
        if (len(found) == 2 and {key for key, _ in found} == {"body", "responseobject"}
                and found[0][1] == found[1][1]):
            return found[0][1]
        failure("The lookup response has no unambiguous record collection")

    return unwrap(value, 0)


def record_value(record, field, source=None):
    matches = [v for k, v in record.items() if norm(k) == norm(field)]
    if norm(field) == "id" and source:
        parts = source.strip("/").split("/")
        controller = parts[-2] if len(parts) >= 2 else ""
        entity_ids = [v for k, v in record.items() if controller and norm(k) == norm(controller + "Id")]
        if len(entity_ids) == 1:
            if len(matches) == 1 and matches[0] != entity_ids[0]:
                raise RegistryError(f"ERP record has conflicting 'Id' and '{controller}Id' fields from {source}")
            if not matches:
                matches = entity_ids
    if len(matches) != 1:
        safe_keys = [k for k in record if isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,39}", k)]
        related = [k for k in safe_keys if norm(k).endswith(norm(field))]
        preview = related[:12] if related else safe_keys[:12]
        more = len(related if related else safe_keys) - len(preview)
        available = ", ".join(preview) + (f", +{more} more" if more else "")
        where = f" from {source}" if source else ""
        raise RegistryError(f"ERP record has no unambiguous '{field}' field{where}; available field names: {available or '(none)'}")
    return matches[0]


def response_record(value, id_field, record_id):
    """One exact Get-by-ID result, including JSON-encoded APM envelopes."""
    found = []
    def visit(node, depth=0):
        if depth > 8:
            raise RegistryError("ERP record envelope is nested too deeply")
        if isinstance(node, str):
            try:
                node = json.loads(node)
            except ValueError:
                return
        if isinstance(node, list):
            for item in node:
                visit(item, depth + 1)
        elif isinstance(node, dict):
            ids = [v for k, v in node.items() if norm(k) == norm(id_field)]
            if len(ids) == 1 and str(ids[0]) == str(record_id):
                if node not in found:
                    found.append(node)
                return
            for key, child in node.items():
                if norm(key) in {"body", "responseobject", "data", "result", "items", "records", "rows"}:
                    visit(child, depth + 1)
    visit(value)
    if len(found) != 1:
        raise RegistryError("ERP Get response did not contain exactly one record with the saved ID")
    return found[0]


class ServiceRegistry:
    def __init__(self, directory=None):
        directory = Path(directory or Path(__file__).resolve().parents[1] / "service_paths")
        self.routes = {}
        self.commit = None
        with (directory / "index.csv").open(encoding="utf-8-sig", newline="") as stream:
            index = list(csv.DictReader(stream))
        for module in index:
            filename = module["csv_file"]
            if Path(filename).name != filename:
                raise RegistryError("Invalid CSV index filename")
            with (directory / filename).open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    commit = row["source_commit"]
                    if self.commit and self.commit != commit:
                        raise RegistryError("Service exports contain mixed source commits")
                    self.commit = commit
                    self.routes.setdefault(row["service_key"], set()).add("/" + row["service_path"].lstrip("/"))
        self.pickers = {}
        self.aliases = {}

    async def load_pickers(self):
        def read():
            from service.gitlab_service import get_gitlab_service
            project = get_gitlab_service()._project
            def fetch(path):
                return base64.b64decode(project.files.get(file_path=path, ref=self.commit).content).decode("utf-8")
            root = "projects/gbhost/public/picklist/"
            definitions = json.loads(fetch(root + "allpicklist.json"))
            source = fetch(root + "picklisturl.ts")
            # Preserve string literals while removing comments.
            source = re.sub(r"('[^'\n]*'|\"[^\"\n]*\")|//[^\n]*|/\*[\s\S]*?\*/",
                            lambda m: m.group(1) or "", source)
            aliases = dict(re.findall(r"public\s+static\s+(\w+)\s*=\s*['\"]([^'\"]+)['\"]", source))
            return definitions, aliases
        self.pickers, self.aliases = await asyncio.to_thread(read)

    @staticmethod
    def _exact(mapping, name):
        if name in mapping:
            return mapping[name]
        keys = [key for key in mapping if norm(key) == norm(name)]
        if len(keys) != 1:
            raise RegistryError(f"No unique frontend mapping for '{name}'")
        return mapping[keys[0]]

    def path(self, key):
        paths = self._exact(self.routes, key)
        if len(paths) != 1:
            raise RegistryError(f"Conflicting service paths for '{key}'")
        return next(iter(paths))

    def picker(self, field):
        source = field.get("lookup_source")
        if not source:
            raise RegistryError(f"{field['field_name']}: PIE has no lookup source")
        try:
            definition = self._exact(self.pickers, source)
        except RegistryError:
            # PIE may hold the PicklistUrl alias, rather than the JSON definition key.
            candidates = [v for v in self.pickers.values() if norm(v.get("PicklistUrl")) == norm(source)]
            unique = {json.dumps(v, sort_keys=True): v for v in candidates}
            if len(unique) != 1:
                raise RegistryError(f"{source}: ambiguous or missing picker definition") from None
            definition = next(iter(unique.values()))
        key = self._exact(self.aliases, definition["PicklistUrl"])
        path = self.path(key)
        selection = str(definition.get("PicklistSelection") or "").split(",")
        if len(selection) != 1 or not selection[0].strip():
            raise RegistryError(f"{source}: composite/missing picker ID requires an explicit mapping")
        columns = [s.strip() for s in str(definition.get("PicklistDisplayText") or "").split(",") if s.strip()]
        # PIE's lookupDisplay column is authoritative when the frontend picker
        # exposes a domain-specific name such as CategoryName or MeterShareName.
        wanted = norm(field.get("fk_column"))
        matching = [c for c in columns if wanted and norm(c) == wanted]
        if len(matching) > 1:
            raise RegistryError(f"{source}: ambiguous display column for {field['field_name']}")
        if not matching and wanted:
            raise RegistryError(f"{source}: picker has no PIE display column {field['fk_column']}")
        role = "Code" if field["field_name"].lower().endswith("code") else "Name"
        if not matching:
            matching = [c for c in columns if norm(c) == norm(role)]
        if not matching:
            matching = [c for c in columns if norm(c) == norm(field["field_name"])]
        if not matching and len(columns) == 1:
            matching = columns
        if len(matching) != 1:
            raise RegistryError(f"{source}: cannot determine the display column for {field['field_name']}")
        params = str(definition.get("Params") or "")
        if "{" in params or "}" in params:
            raise RegistryError(f"{source}: dynamic picker parameters require explicit context")
        query = dict(parse_qsl(urlsplit(params).query, keep_blank_values=True))
        return {"path": path, "key": key, "id": selection[0].strip(), "display": matching[0],
                "columns": columns, "query": query, "source": source}

    def save_path(self, screen, module="", lookup_path=None):
        if lookup_path:
            entity_path = lookup_path.rsplit("/", 1)[0]
            paths = {p for values in self.routes.values() for p in values
                     if p.rsplit("/", 1)[0] == entity_path and p.rsplit("/", 1)[-1].lower().startswith("save")}
        else:
            candidates = [(k, p) for k, paths in self.routes.items() for p in paths
                          if len(k.split(".")) >= 3 and norm(k.split(".")[1]) == norm(screen)
                          and p.rsplit("/", 1)[-1].lower().startswith("save")]
            if not candidates:
                # Frontend aliases may shorten the ERP screen name: for example
                # Skill.Domain.Save belongs to the Skill Domain controller.
                candidates = [(k, p) for k, paths in self.routes.items() for p in paths
                              if norm(p.split("/")[-2]) == norm(screen)
                              and p.rsplit("/", 1)[-1].lower().startswith("save")]
            preferred = [(k, p) for k, p in candidates if norm(k.split(".")[0]) == norm(module)]
            paths = {p for _, p in preferred or candidates}
        if len(paths) != 1:
            raise RegistryError(f"{screen}: no unique Save service in the exported registry")
        return next(iter(paths))

    def screen_picker(self, save_path):
        controller = save_path.rsplit("/", 1)[0]
        candidates = {}
        for name in self.pickers:
            try:
                p = self.picker({"field_name": "Name", "lookup_source": name})
            except (RegistryError, KeyError):
                continue
            if p["path"].rsplit("/", 1)[0] != controller or any(
                norm(k) not in {"firstnumber", "maxresult", "pagesize", "pagenumber", "skip", "take"}
                for k in p["query"]
            ):
                continue
            if not p["path"].rsplit("/", 1)[-1].lower().startswith("getselectlist"):
                continue
            # Different visual layouts (thumbnail/machine columns) can be the
            # same read-back service. Those columns do not change its identity.
            identity = (p["path"], p["id"], p["display"])
            if identity in candidates:
                p["columns"] = sorted(set(p["columns"]) | set(candidates[identity]["columns"]))
            candidates[identity] = p
        if len(candidates) != 1:
            raise RegistryError(f"{save_path}: no unique unfiltered picker for duplicate checking/read-back")
        return next(iter(candidates.values()))

    async def read_operation(self, save_path, host):
        """Resolve the same controller's exact Get service, not a select-list guess."""
        controller = save_path.rsplit("/", 1)[0]
        entity = controller.rsplit("/", 1)[-1]
        candidates = {p for paths in self.routes.values() for p in paths
                      if p.rsplit("/", 1)[0] == controller
                      and norm(p.rsplit("/", 1)[-1]) == norm("Get" + entity)}
        if len(candidates) != 1:
            raise RegistryError(f"{entity}: no unique Get-by-ID service for confirming saved values")
        op = await self.operation(next(iter(candidates)), host)
        ids = [p for p in op["parameters"] if p.get("in") == "query"
               and norm(p.get("name")).endswith("id")]
        if op["method"] != "GET" or len(ids) != 1:
            raise RegistryError(f"{entity}: Get-by-ID requires an explicit query ID mapping")
        return op, ids[0]["name"]

    async def operation(self, path, host, *, save=False):
        prefix, sep, endpoint = path.lstrip("/").partition("/")
        modules = [m["module"] for m in APM_MODULES if m["path"] == prefix]
        if not sep or len(modules) != 1:
            raise RegistryError(f"No OpenAPI module for {path}")
        # OpenAPI is served by the documentation host. The chosen target host is
        # used only when executing the resolved read/save service.
        spec = await get_swagger_spec(prefix, modules[0])
        entries = [(p, item) for p, item in spec.get("paths", {}).items()
                   if p.rstrip("/").casefold() in {("/" + endpoint).rstrip("/").casefold(), path.rstrip("/").casefold()}]
        if len(entries) != 1:
            raise RegistryError(f"{path}: operation absent or ambiguous in the target OpenAPI")
        actual, item = entries[0]
        methods = [m for m in (("post", "put") if save else ("get", "post")) if m in item]
        if len(methods) != 1:
            raise RegistryError(f"{path}: HTTP method needs an explicit mapping")
        method = methods[0]
        op = item[method]
        request = dereference(spec, op.get("requestBody", {}))
        content = request.get("content", {})
        schema = dereference(spec, (content.get("application/json") or {}).get("schema", {}))
        if content and "application/json" not in content:
            raise RegistryError(f"{path}: unsupported request content type")
        parameters = [dereference(spec, p) for p in item.get("parameters", []) + op.get("parameters", [])]
        if save and not schema.get("properties"):
            raise RegistryError(f"{path}: no object request schema")
        return {"path": path, "method": method.upper(), "schema": schema, "spec": spec,
                "parameters": parameters, "request_required": bool(request.get("required"))}
