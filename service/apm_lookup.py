"""
APM's own numeric IDs, read back from APM.

A child record is saved with the INTERNAL id of its parent (Skill Group -> DomainId: -1499999886), not with the parent's
code (MANU-004). That id only exists once the parent has been saved in APM, and the generated rows only carry the code.
So, right before a row is pushed:

  fill_foreign_ids()   for every integer "<Parent>Id" field of the save form that the row left empty, find the parent's code
                       in the row (DomainName / DomainCode ...), look that record up in APM and put its real id in the body.
                       When the parent is not in APM yet, the row is NOT sent: the failure says which parent to push first.
  verify_active()      after a record with an active flag was saved, read it back and say so when APM holds a different
                       active state than the one that was sent.

The parent is found through APM's own swagger: a read operation (Get / List / Lookup / Search) of the parent's entity in the
same module. Whatever worked once is remembered. Every function is failure-safe: a lookup problem produces a clear message or
a warning, never an exception into the push.

If a parent cannot be found this way, add its read call to KNOWN_LOOKUPS below (see the comment there).
"""

import json
import logging
import asyncio
import os
import re
import time

import httpx

from localedata.apm_modules import call_url
from service import active_flags
from service.apm_client import get_swagger_spec
from service.apm_session import clean_header

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 20
MAX_OPERATIONS_TRIED = 6
CACHE_SECONDS = 600

# Optional hard-wired read calls, for a parent whose lookup cannot be found automatically. Key = the parent's name as in the
# "<Parent>Id" field (normalised, lower case, no punctuation); value = {"method": "GET"|"POST", "path": "/SkillDomain/GetSkillDomains"}.
# Example:  "domain": {"method": "GET", "path": "/SkillDomain/GetSkillDomains"}
KNOWN_LOOKUPS: dict[str, dict] = {}


class RecordNotFound(ValueError):
    """The ID (or business key) is not in the target table: the record is not there (any more)."""


def _server_key(api_host):
    from service.apm_targets import APM_SERVERS
    host = str(api_host or "").rstrip("/").lower()
    return next((k for k, v in APM_SERVERS.items() if v["host"].rstrip("/").lower() == host), "")


def target_sql_settings(session):
    """SQL access to the connected target. Always on: no switch, no per-target setup.

    The DATABASE comes only from the authenticated APM session (any profile can use any target). The SQL Server host and the
    SELECT-only login are set once in .env (ERP_SQL_HOST / ERP_SQL_USER / ERP_SQL_PASSWORD); a host for one APM server can be
    given as ERP_SQL_HOST_QCWS / _QCLS / _DEV, which wins over ERP_SQL_HOST."""
    database = str(session.database or "").strip()
    if not database or any(ord(c) < 32 for c in database):
        raise ValueError("The authenticated APM session has no valid database name")
    header_db = next((str(v) for k, v in session.header.items() if k.lower() == "databasename"), database)
    if header_db.casefold() != database.casefold():
        raise ValueError("APM session and login header disagree about the target database")
    key = _server_key(session.api_host)
    host = (os.getenv("ERP_SQL_HOST_" + key.upper(), "") if key else "") or os.getenv("ERP_SQL_HOST", "")
    settings = {"SERVER": host, "UID": os.getenv("ERP_SQL_USER", ""), "PWD": os.getenv("ERP_SQL_PASSWORD", "")}
    if not all(settings.values()):
        raise ValueError("Set ERP_SQL_HOST, ERP_SQL_USER and ERP_SQL_PASSWORD in .env: the target database is read after every push")
    settings.update(DRIVER=os.getenv("ERP_SQL_DRIVER", "ODBC Driver 18 for SQL Server"),
                    DATABASE=database, Encrypt="yes", ApplicationIntent="ReadOnly",
                    TrustServerCertificate="yes" if os.getenv("ERP_SQL_TRUST_CERTIFICATE", "false").lower() == "true" else "no")
    return settings


def _sql_identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", value):
        raise ValueError("PIE SQL mapping must contain simple, explicit table/column identifiers")
    return "[" + value + "]"


async def read_target_sql_record(session, table, columns, record_id, *, verify_only=False):
    """Read ONE API-authorized ID via explicit PIE columns; never discover picklist eligibility.

    All queries are SELECTs. Deploy with a SELECT-only login (ApplicationIntent
    is a routing hint, not a substitute for SQL permissions). No arbitrary SQL.
    """
    settings = target_sql_settings(session)
    parts = str(table if not verify_only else "dbo.unused").split(".")
    if len(parts) == 1:
        parts = ["dbo", parts[0]]
    if len(parts) != 2:
        raise ValueError("Cross-database SQL mappings are not allowed")
    schema, name = parts
    quoted_table = ".".join(_sql_identifier(p) for p in parts)
    if not verify_only and (not columns or record_id in (None, "") or isinstance(record_id, bool)):
        raise ValueError("SQL read requires an explicit column mapping and a confirmed ERP ID")
    selected = ", ".join(_sql_identifier(col) + " AS " + _sql_identifier(field) for field, col in (columns or {}).items())

    def read():
        import pyodbc
        # ODBC brace quoting protects credentials and database names containing delimiters.
        connection_string = ";".join(k + "={" + str(v).replace("}", "}}") + "}" for k, v in settings.items())
        try:
            connection = pyodbc.connect(connection_string, timeout=10, autocommit=True)
            try:
                connection.timeout = 20
                cursor = connection.cursor()
                actual = cursor.execute("SELECT DB_NAME()").fetchone()[0]
                if str(actual).casefold() != settings["DATABASE"].casefold():
                    raise ValueError("SQL connection opened a different database; lookup stopped")
                if verify_only:
                    return {}
                keys = cursor.execute(
                    "SELECT c.name FROM sys.indexes i JOIN sys.index_columns ic "
                    "ON ic.object_id=i.object_id AND ic.index_id=i.index_id "
                    "JOIN sys.columns c ON c.object_id=ic.object_id AND c.column_id=ic.column_id "
                    "JOIN sys.tables t ON t.object_id=i.object_id JOIN sys.schemas s ON s.schema_id=t.schema_id "
                    "WHERE i.is_primary_key=1 AND ic.key_ordinal>0 AND s.name=? AND t.name=?",
                    schema, name).fetchall()
                if len(keys) != 1:
                    raise ValueError("SQL read needs a verified single-column primary key")
                found = cursor.execute(f"SELECT TOP (2) {selected} FROM {quoted_table} WHERE {_sql_identifier(keys[0][0])}=?",
                                       record_id).fetchall()
                if not found:
                    raise RecordNotFound("The ERP ID is not in the mapped target table")
                if len(found) != 1:
                    raise ValueError("The ERP ID was found more than once in the mapped target table")
                # JSON-safe values, preserving the SQL values rather than generated guesses.
                from fastapi.encoders import jsonable_encoder
                return jsonable_encoder(dict(zip(columns, found[0])))
            finally:
                connection.close()
        except pyodbc.Error:
            # Driver errors may contain connection details; do not expose them in run logs.
            raise ValueError("Target SQL read failed. Check the read-only login, driver, TLS and PIE mapping.") from None

    return await asyncio.to_thread(read)

async def find_target_sql_record(session, table, match, columns=None):
    """Find the ONE record just saved, in the target table PIE names, by its business key (e.g. {"DomainCode": "PRD"}).

    Returns {"id": <the table's single-column primary key>, "values": {alias: value}} or None when no row matches.
    More than one matching row raises. `columns` is {alias: column} of extra values to read for later request bodies.
    SELECT only, explicit identifiers only."""
    settings = target_sql_settings(session)
    parts = str(table or "").split(".")
    if len(parts) == 1:
        parts = ["dbo", parts[0]]
    if len(parts) != 2:
        raise ValueError("Cross-database SQL mappings are not allowed")
    if not match:
        raise ValueError("SQL lookup needs at least one business-key column")
    schema, name = parts
    quoted_table = ".".join(_sql_identifier(p) for p in parts)
    columns = dict(columns or {})
    where = " AND ".join(f"LTRIM(RTRIM({_sql_identifier(c)}))=?" for c in match)
    args = [str(v).strip() for v in match.values()]

    def read():
        import pyodbc
        connection_string = ";".join(k + "={" + str(v).replace("}", "}}") + "}" for k, v in settings.items())
        try:
            connection = pyodbc.connect(connection_string, timeout=10, autocommit=True)
            try:
                connection.timeout = 20
                cursor = connection.cursor()
                actual = cursor.execute("SELECT DB_NAME()").fetchone()[0]
                if str(actual).casefold() != settings["DATABASE"].casefold():
                    raise ValueError("SQL connection opened a different database; lookup stopped")
                keys = cursor.execute(
                    "SELECT c.name FROM sys.indexes i JOIN sys.index_columns ic "
                    "ON ic.object_id=i.object_id AND ic.index_id=i.index_id "
                    "JOIN sys.columns c ON c.object_id=ic.object_id AND c.column_id=ic.column_id "
                    "JOIN sys.tables t ON t.object_id=i.object_id JOIN sys.schemas s ON s.schema_id=t.schema_id "
                    "WHERE i.is_primary_key=1 AND ic.key_ordinal>0 AND s.name=? AND t.name=?", schema, name).fetchall()
                if len(keys) != 1:
                    raise ValueError("SQL lookup needs a table with a single-column primary key")
                extra = "".join(", " + _sql_identifier(col) + " AS " + _sql_identifier(alias) for alias, col in columns.items())
                found = cursor.execute(
                    f"SELECT TOP (2) {_sql_identifier(keys[0][0])} AS [__id]{extra} FROM {quoted_table} WHERE {where}", *args).fetchall()
                if not found:
                    return None
                if len(found) > 1:
                    raise ValueError("More than one target row matches this business key")
                from fastapi.encoders import jsonable_encoder
                return {"id": jsonable_encoder(found[0][0]), "values": jsonable_encoder(dict(zip(columns, found[0][1:])))}
            finally:
                connection.close()
        except pyodbc.Error:
            raise ValueError("Target SQL lookup failed. Check the read-only login, driver, TLS and PIE mapping.") from None

    return await asyncio.to_thread(read)


# ---- Finding the table when PIE names none -------------------------------------------------------------------------------
# The target's tables and columns are read once per (SQL server, database) and kept for a while. A table is chosen by how well
# its columns match the record's own code/name fields AND how close its name is to the screen's name; the choice is accepted
# only when the record that was just pushed is really found in it, and never when two tables tie.
CATALOG_SECONDS = 1800
MIN_NAME_SIMILARITY = 0.55
_CATALOG: dict[tuple, tuple[float, dict]] = {}
_CHOSEN: dict[tuple, str] = {}
_ROLE_WORDS = ("code", "name", "title")


def _flat(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


async def table_catalog(session):
    """{"dbo.TABLE": {flat column name: column name}} of the connected database (base tables, simple identifiers only)."""
    settings = target_sql_settings(session)
    key = (settings["SERVER"].lower(), settings["DATABASE"].lower())
    cached = _CATALOG.get(key)
    if cached and time.time() - cached[0] < CATALOG_SECONDS:
        return cached[1]

    def read():
        import pyodbc
        connection_string = ";".join(k + "={" + str(v).replace("}", "}}") + "}" for k, v in settings.items())
        try:
            connection = pyodbc.connect(connection_string, timeout=10, autocommit=True)
            try:
                connection.timeout = 60
                cursor = connection.cursor()
                actual = cursor.execute("SELECT DB_NAME()").fetchone()[0]
                if str(actual).casefold() != settings["DATABASE"].casefold():
                    raise ValueError("SQL connection opened a different database; lookup stopped")
                rows = cursor.execute(
                    "SELECT c.TABLE_SCHEMA, c.TABLE_NAME, c.COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS c "
                    "JOIN INFORMATION_SCHEMA.TABLES t ON t.TABLE_SCHEMA=c.TABLE_SCHEMA AND t.TABLE_NAME=c.TABLE_NAME "
                    "WHERE t.TABLE_TYPE='BASE TABLE'").fetchall()
                return rows
            finally:
                connection.close()
        except pyodbc.Error:
            raise ValueError("Could not list the target database tables. Check the read-only login, driver and TLS.") from None

    catalog: dict[str, dict] = {}
    for schema, table, column in await asyncio.to_thread(read):
        if all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", str(x)) for x in (schema, table, column)):
            catalog.setdefault(f"{schema}.{table}", {})[_flat(column)] = column
    _CATALOG[key] = (time.time(), catalog)
    return catalog


def rank_tables(catalog, screen_name, fields):
    """Closest tables first: [(score, table, {field: column})]. `fields` = the record's own code/name/title fields.
    A table must hold a column for EVERY one of them (the field's own name, else the bare Code/Name/Title) and its name must be
    close to the screen's name (MSKILLDOMAIN ~ Skill Domain). Pure function, no SQL."""
    import difflib
    screen = _flat(screen_name)
    ranked = []
    for table, columns in catalog.items():
        bare = _flat(table.split(".")[-1])
        similarity = max(difflib.SequenceMatcher(None, screen, name).ratio() for name in {bare, bare[1:]} if name)
        if screen and (screen in bare or bare in screen):
            similarity = max(similarity, 0.9)
        if similarity < MIN_NAME_SIMILARITY:
            continue
        found, score = {}, similarity * 10
        for field in fields:
            exact = columns.get(_flat(field))
            role = next((r for r in _ROLE_WORDS if _flat(field).endswith(r)), None)
            if exact:
                found[field] = exact
                score += 3
            elif role and columns.get(role):
                found[field] = columns[role]
                score += 1
        if len(found) == len(fields):
            ranked.append((score, table, found))
    return sorted(ranked, key=lambda r: (-r[0], r[1]))


async def discover_and_find(session, screen_key, screen_name, role_values, extra_fields=()):
    """Find the record that was just pushed when PIE names no table: {"id", "values", "table"} or None when no candidate
    table holds it. Raises when two tables both hold it. `role_values` = {code/name/title field: pushed value}."""
    settings = target_sql_settings(session)
    scope = (settings["SERVER"].lower(), settings["DATABASE"].lower(), str(screen_key).upper())
    catalog = await table_catalog(session)
    ranked = rank_tables(catalog, screen_name, role_values)
    chosen = _CHOSEN.get(scope)
    if chosen:
        ranked.sort(key=lambda r: r[1] != chosen)
        candidates = ranked[:1] if ranked and ranked[0][1] == chosen else ranked[:3]
    else:
        candidates = [r for r in ranked if ranked and r[0] >= ranked[0][0] - 2][:3]
    found, problems = [], []
    for _, table, cols in candidates:
        match = {cols[f]: v for f, v in role_values.items()}
        extra = {f: catalog[table][_flat(f)] for f in extra_fields if _flat(f) in catalog[table]}
        try:
            record = await find_target_sql_record(session, table, match, extra)
        except ValueError as exc:
            problems.append(f"{table}: {exc}")
            continue
        if record:
            found.append((table, record))
    if len(found) > 1:
        raise ValueError("The pushed record is in more than one target table (" + ", ".join(t for t, _ in found)
                         + "); the table must be named in PIE")
    if not found:
        if problems and len(problems) == len(candidates):
            raise ValueError("; ".join(problems[:2]))
        return None
    _CHOSEN[scope] = found[0][0]
    return {"id": found[0][1]["id"], "values": found[0][1]["values"], "table": found[0][0]}


_ID_CACHE: dict[tuple, tuple[float, int, bool | None]] = {}   # key -> (time, id, active)
# Ids APM handed back when WE saved a parent in this server's life: (api host, target, stem, code or name) -> id. The most
# reliable source: no lookup, no paging, and it is the exact record that was pushed (also when its code was renamed).
_SAVED_IDS: dict[tuple, int] = {}
_OP_CACHE: dict[tuple, tuple[str, str]] = {}                  # (host, prefix, stem) -> (method, path) that worked

_SYSTEM_ID = re.compile(r"(createdby|modifiedby|tenant|source|client|user|role|ou|version|session|device|app|server|realm)id$", re.I)
_WRITE_WORDS = ("save", "delete", "remove", "update", "import", "export", "upload", "validate", "check", "insert", "create")
# APM's own list calls (GetSkillDomainList?FirstNumber=1&MaxResult=...) page with FirstNumber / MaxResult, so those are opened wide too.
_PAGE_KEYS = {
    "pagesize": 5000, "pagenumber": 1, "pageno": 1, "pageindex": 1, "page": 1, "top": 5000, "limit": 5000,
    "firstnumber": 1, "maxresult": 5000, "maxresults": 5000, "startindex": 0, "skip": 0, "take": 5000,
}


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _is_int_text(v) -> bool:
    return isinstance(v, str) and re.fullmatch(r"-?\d+", v.strip() or "x") is not None


# ----------------------------------------------------------------------------------------------------------------------
# finding the read operation in the swagger
# ----------------------------------------------------------------------------------------------------------------------

def _schema_props(spec: dict, schema: dict | None) -> list[str]:
    if not isinstance(schema, dict):
        return []
    ref = schema.get("$ref")
    if ref:
        schema = spec.get("components", {}).get("schemas", {}).get(ref.rsplit("/", 1)[-1], {})
    return list((schema.get("properties") or {}).keys())


def _read_operations(spec: dict, stem: str, exact_entity: str | None = None) -> list[dict]:
    """Read operations (GET / POST) of the entity the stem names, best first."""
    found: list[dict] = []
    for path, methods in (spec.get("paths") or {}).items():
        if "{" in path:
            continue  # needs an id in the address: not a list
        segs = [s for s in path.strip("/").split("/") if s]
        if not segs:
            continue
        entity_n = _norm(segs[0])
        if exact_entity:
            if entity_n != _norm(exact_entity):
                continue
        elif not stem or stem not in entity_n:
            continue
        last = segs[-1].lower()
        if len(segs) > 1 and any(w in last for w in _WRITE_WORDS):
            continue
        if len(segs) > 1 and not re.match(r"(get|list|search|lookup|fetch|all|find|query)", last):
            continue
        for method in ("get", "post"):
            op = (methods or {}).get(method)
            if not op:
                continue
            params = [p for p in (op.get("parameters") or []) if isinstance(p, dict) and "$ref" not in p]
            body_schema = (((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema")
            body_props = _schema_props(spec, body_schema)
            score = (
                0 if entity_n.endswith(stem) else 1,            # SkillDomain before SkillDomainMapping
                len(entity_n),
                0 if any(w in last for w in ("lookup", "list", "getall", "search")) else 1,
                0 if method == "get" else 1,
            )
            found.append({"method": method.upper(), "path": path, "params": params, "body_props": body_props, "score": score})
    found.sort(key=lambda o: o["score"])
    return found[:MAX_OPERATIONS_TRIED]


def _build_request(op: dict, code: str | None) -> tuple[dict | None, dict | None]:
    """(query params, JSON body) for a read operation: page size wide open, and the code in any search-like field."""
    params: dict = {}
    for p in op["params"]:
        if p.get("in") != "query":
            continue
        n = _norm(p.get("name"))
        if n in _PAGE_KEYS:
            params[p["name"]] = _PAGE_KEYS[n]
        elif code and any(w in n for w in ("search", "keyword", "filter", "text")):
            params[p["name"]] = code
    body: dict | None = None
    if op["method"] == "POST":
        body = {}
        for name in op["body_props"]:
            n = _norm(name)
            if n in _PAGE_KEYS:
                body[name] = _PAGE_KEYS[n]
            elif code and any(w in n for w in ("search", "keyword", "filter", "text")):
                body[name] = code
    return (params or None), body


# ----------------------------------------------------------------------------------------------------------------------
# calling it and reading the answer
# ----------------------------------------------------------------------------------------------------------------------

_LAST_CALL_NOTE: dict[str, str] = {"why": ""}  # what the latest _call saw, for a message that says what really happened


async def _call(method: str, url: str, login_header: str, params, body):
    _LAST_CALL_NOTE["why"] = ""
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            resp = await client.request(
                method, url,
                headers={"Login": clean_header(login_header).encode("utf-8"), "Content-Type": "application/json", "accept": "application/json"},
                params=params, json=body,
            )
    except httpx.HTTPError as e:
        logger.info("apm lookup: %s %s failed to connect: %s", method, url, e)
        _LAST_CALL_NOTE["why"] = "could not connect"
        return None
    if resp.is_error:
        logger.info("apm lookup: %s %s -> HTTP %s", method, url, resp.status_code)
        _LAST_CALL_NOTE["why"] = f"HTTP {resp.status_code}"
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def _items(node, depth: int = 0) -> list[dict]:
    """The first list of records inside APM's answer, whatever envelope it comes in (a Body / ResponseObject that is itself
    JSON text, a Data / Result list, or the list itself)."""
    if depth > 6:
        return []
    if isinstance(node, str):
        t = node.strip()
        if t[:1] in "[{":
            try:
                return _items(json.loads(t), depth + 1)
            except ValueError:
                return []
        return []
    if isinstance(node, list):
        if node and all(isinstance(x, dict) for x in node):
            return node
        return []
    if isinstance(node, dict):
        for v in node.values():
            got = _items(v, depth + 1)
            if got:
                return got
    return []


def _match(items: list[dict], stem: str, code: str) -> dict | None:
    """The record whose any text value equals the code (its code or its name), case-insensitive."""
    want = code.strip().casefold()
    for it in items:
        for v in it.values():
            if isinstance(v, str) and v.strip().casefold() == want:
                return it
    return None


def _id_of(item: dict, stem: str) -> int | None:
    keys = list(item.keys())
    for k in keys:
        if _norm(k) == f"{stem}id" and isinstance(item[k], int) and not isinstance(item[k], bool):
            return item[k]
    for k in keys:
        if _norm(k).endswith(f"{stem}id") and isinstance(item[k], int) and not isinstance(item[k], bool):
            return item[k]
    for k in keys:
        if _norm(k) == "id" and isinstance(item[k], int) and not isinstance(item[k], bool):
            return item[k]
    return None


def _active_of(item: dict) -> bool | None:
    for k, v in item.items():
        if active_flags.is_active_field(k):
            return active_flags.meaning(k, v)
    return None


async def _find_record(
    *, path_prefix: str, module_name: str, api_host: str | None, login_header: str, stem: str, code: str,
    exact_entity: str | None = None,
) -> tuple[dict | None, str | None]:
    """(the APM record for that code, None) or (None, why it was not found)."""
    scope = (api_host or "", path_prefix, exact_entity or stem)
    ops: list[dict] = []
    known = KNOWN_LOOKUPS.get(stem)
    if known:
        ops.append({"method": known["method"].upper(), "path": known["path"], "params": [], "body_props": [], "score": ()})
    else:
        try:
            spec = await get_swagger_spec(path_prefix, module_name)
        except Exception as e:  # noqa: BLE001
            return None, f"APM's API description of module {module_name} could not be read ({e})"
        ops = _read_operations(spec, stem, exact_entity)
        remembered = _OP_CACHE.get(scope)
        if remembered:  # the call that worked before goes first
            ops.sort(key=lambda o: 0 if (o["method"], o["path"]) == remembered else 1)
    if not ops:
        return None, f"no read call for '{stem}' was found in APM's API"

    tried: list[str] = []
    for op in ops:
        params, body = _build_request(op, code)
        parsed = await _call(op["method"], call_url(path_prefix, op["path"], api_host), login_header, params, body)
        label = f"{op['method']} {op['path']}"
        if parsed is None:
            tried.append(f"{label}: failed ({_LAST_CALL_NOTE['why'] or 'no answer'})")
            continue
        items = _items(parsed)
        if not items:
            tried.append(f"{label}: answered but returned no records")
            continue
        hit = _match(items, stem, code)
        if hit is not None:
            _OP_CACHE[scope] = (op["method"], op["path"])
            return hit, None
        tried.append(f"{label}: read {len(items)} record(s), none named '{code}'")
    return None, "no record with that code came back from APM (" + "; ".join(tried or ["no read call could be tried"]) + ")"


# ----------------------------------------------------------------------------------------------------------------------
# public: remember the id APM gives a record we saved
# ----------------------------------------------------------------------------------------------------------------------

_CACHE_KEY_ID = re.compile(r":(-?\d+):\d+\s*$")


def extract_saved_id(response, stem: str) -> int | None:
    """The id APM gave the record it just saved, when the answer carries one (an id key, or a record in Body / ResponseObject).
    The save answer of Skill Domain has none, so None is the normal result there."""
    try:
        if not isinstance(response, dict):
            return None
        for k, v in response.items():
            if _norm(k) in (f"{stem}id", "id") and isinstance(v, int) and not isinstance(v, bool) and v != 0:
                return v
        for name in ("ResponseObject", "Body"):
            raw = response.get(name)
            if isinstance(raw, str) and raw.strip()[:1] in "[{":
                try:
                    node = json.loads(raw)
                except ValueError:
                    continue
                node = node[0] if isinstance(node, list) and node else node
                if isinstance(node, dict):
                    got = _id_of(node, stem)
                    if got:
                        return got
        # NOT the CacheKey ("Skill:Domain:-1399999868:0"): that number is the same for every record (a cache scope), it is
        # not the record's id. Without an id of its own in the answer, the id is read back from APM when a child needs it.
    except Exception:  # noqa: BLE001
        logger.exception("apm lookup: could not read the saved id")
    return None


def remember_saved(*, response, body: dict, row: dict, scalar_fields: dict, api_host: str | None, scope: str) -> str | None:
    """After a successful save: keep APM's id of the record under its code and its name (as pushed AND as generated), so a child
    screen (Skill Group -> DomainId) finds it at once. Returns a note for the push log, or None."""
    try:
        own = next((n for n in scalar_fields if n.endswith("Id") and len(n) > 2), None)
        if not own:
            return None
        stem = _norm(own[:-2])
        rid = extract_saved_id(response, stem)
        if rid is None:
            return None  # normal for screens whose save answer has no id: it is looked up in APM when a child screen needs it
        texts = set()
        for src in (body, row):
            for k, v in (src or {}).items():
                kn = _norm(k)
                if isinstance(v, str) and v.strip() and (kn.endswith("code") or kn.endswith("name")) and _norm(k).startswith(stem):
                    texts.add(v.strip().casefold())
        for t in texts:
            _SAVED_IDS[(api_host or "", scope, stem, t)] = rid
        return f"{own}: APM gave this record id {rid}" if texts else None
    except Exception:  # noqa: BLE001
        logger.exception("apm lookup: could not remember the saved id")
        return None


# ----------------------------------------------------------------------------------------------------------------------
# public: fill the parent ids before a push
# ----------------------------------------------------------------------------------------------------------------------

def _wanted_id_fields(body: dict, scalar_fields: dict) -> list[tuple[str, str]]:
    """[(schema field, stem)] for the integer '<Parent>Id' fields the body has no value for (the record's own key, the first
    field, and the system ids are not parents)."""
    out: list[tuple[str, str]] = []
    for i, (name, meta) in enumerate(scalar_fields.items()):
        if i == 0 or not name.endswith("Id") or len(name) <= 2:
            continue
        if (meta or {}).get("type") != "integer" or _SYSTEM_ID.search(name):
            continue
        if body.get(name) not in (None, "", 0):
            continue
        out.append((name, _norm(name[:-2])))
    return out


def _code_in_row(row: dict, stem: str) -> tuple[str, str] | None:
    """(row key, text value) that names the parent of this stem: DomainName, DomainCode, Domain ..."""
    cands = [(k, v) for k, v in row.items() if isinstance(v, str) and v.strip() and _norm(k).startswith(stem)]
    if not cands:
        return None

    def rank(kv):
        n = _norm(kv[0])
        return (0 if n == f"{stem}code" else 1 if n == stem else 2 if n.endswith("code") else 3)

    cands.sort(key=rank)
    return cands[0]


async def fill_foreign_ids(
    *, body: dict, row: dict, scalar_fields: dict, required: set[str] | None = None,
    path_prefix: str, module_name: str, api_host: str | None, login_header: str, scope: str,
) -> dict:
    """Puts the real APM id of each parent into `body`. Returns {"notes": [...], "errors": [...]}. An error is only reported
    when the id field is required by APM (or the parent is plainly missing), so the push can stop with a clear sentence
    instead of sending a row APM must reject."""
    notes: list[str] = []
    errors: list[str] = []
    required = required or set()
    try:
        for field, stem in _wanted_id_fields(body, scalar_fields):
            found = _code_in_row(row, stem)
            if found is None:
                continue
            key, value = found
            if _is_int_text(value):
                body[field] = int(value.strip())
                notes.append(f"{field}: {value.strip()} (taken from {key})")
                continue

            cache_key = (api_host or "", scope, stem, value.strip().casefold())
            saved = _SAVED_IDS.get(cache_key)
            if saved is not None:
                body[field] = saved
                notes.append(f"{field}: {saved} (id APM gave '{value}' when it was pushed)")
                continue
            cached = _ID_CACHE.get(cache_key)
            if cached and time.time() - cached[0] < CACHE_SECONDS:
                body[field] = cached[1]
                notes.append(f"{field}: {cached[1]} (APM id of '{value}', remembered)")
                continue

            record, why = await _find_record(
                path_prefix=path_prefix, module_name=module_name, api_host=api_host, login_header=login_header,
                stem=stem, code=value,
            )
            pid = _id_of(record, stem) if record else None
            if pid is None:
                parent = stem.capitalize()
                if record is None and why and why.startswith("no record"):
                    errors.append(f"{parent} '{value}' is not in APM yet, so {field} cannot be filled. Push the {parent} screen first, then push this row again.")
                else:
                    # the row names its parent but we have no id for it: sending it would only make APM answer "<Field> is required"
                    errors.append(f"{field} could not be filled for {parent} '{value}': {why or 'APM returned no id for it'}. Push the {parent} screen first, then push this row again.")
                continue
            _ID_CACHE[cache_key] = (time.time(), pid, _active_of(record))
            body[field] = pid
            inactive = _active_of(record) is False
            notes.append(f"{field}: {pid} (APM id of '{value}')" + (" - WARNING: this record is inactive in APM" if inactive else ""))
    except Exception as e:  # noqa: BLE001
        logger.exception("apm lookup: filling parent ids failed")
        notes.append(f"Parent ids could not be looked up ({e}); the row is sent as it is.")
    return {"notes": notes, "errors": errors}


# ----------------------------------------------------------------------------------------------------------------------
# public: read back the active state of a saved record
# ----------------------------------------------------------------------------------------------------------------------

async def verify_active(
    *, body: dict, row: dict, endpoint_path: str, path_prefix: str, module_name: str, api_host: str | None, login_header: str,
) -> str | None:
    """After a successful save: None when APM holds the active state that was sent (or it cannot be checked), else one warning
    sentence for the push log."""
    try:
        field = active_flags.find_field(list(body.keys()))
        if not field:
            return None
        sent = active_flags.meaning(field, body.get(field))
        if sent is None:
            return None
        entity = endpoint_path.strip("/").split("/")[0]
        entity_n = _norm(entity)
        picked = None
        for k, v in row.items():
            kn = _norm(k)
            if isinstance(v, str) and v.strip() and kn.endswith("code") and len(kn) > 4 and kn[:-4] in entity_n:
                picked = v
                break
        if picked is None:
            return None
        record, _ = await _find_record(
            path_prefix=path_prefix, module_name=module_name, api_host=api_host, login_header=login_header,
            stem=entity_n, code=picked, exact_entity=entity,
        )
        if record is None:
            return None
        held = _active_of(record)
        if held is None or held == sent:
            return None
        return (
            f"{field}: sent {'active' if sent else 'inactive'} but APM now holds '{picked}' as "
            f"{'active' if held else 'inactive'} (checked by reading the record back)"
        )
    except Exception:  # noqa: BLE001
        logger.exception("apm lookup: read-back check failed")
        return None