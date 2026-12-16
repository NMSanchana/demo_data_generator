"""Which screen is the parent of a link field, without depending on PIE's table mapping.

A link field carries a picker (lookup_source) and the ID it fills (link_field). The picker's path names a controller
(/sms/SkillDomain/GetSelectListSkillDomain -> SkillDomain). The screen whose Save route has the same controller is the parent;
the screen's own picker is not a parent; a controller no screen of the module owns is an external lookup (another module).
PIE wins: when PIE names a parent (fk_table owner) it is used, and a disagreement with the picker is reported as a gap.
"""
import logging
import re

from service import gap_record
from service.service_registry import RegistryError

logger = logging.getLogger(__name__)


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def controller_of(path: str) -> str:
    parts = str(path or "").strip("/").split("/")
    return parts[1] if len(parts) > 1 else ""


def prefix_of(path: str) -> str:
    return str(path or "").strip("/").split("/")[0]


def build_index(registry, screens, module) -> dict:
    """{norm(save controller): {"screen_id", "screen_name"}} for every screen of the module with a unique Save route."""
    index = {}
    for s in screens:
        try:
            path = registry.save_path(s["screen_name"], module)
        except RegistryError:
            continue
        index.setdefault(_norm(controller_of(path)), {"screen_id": str(s["screen_id"]).upper(), "screen_name": s["screen_name"]})
    return index


def parent_field_for(parent_fields, picker_display, field_name) -> str | None:
    """The parent field that holds the value the child shows: the picker's display column, else the same field name."""
    names = [f["field_name"] for f in parent_fields if not f.get("primary_key")]
    for wanted in (_norm(picker_display), _norm(field_name)):
        found = [n for n in names if _norm(n) == wanted]
        if len(found) == 1:
            return found[0]
    role = _norm(picker_display)
    if role in ("code", "name", "title"):
        found = [n for n in names if _norm(n).endswith(role)]
        if len(found) == 1:
            return found[0]
    return None


def resolve_links(fields, own_screen_id, own_save_path, registry, index, owners=None, *, module="", screen_name="") -> dict:
    """-> {"links": {field_name: {...}}, "gaps": [...]}. Pure given the registry (picker definitions) and the index."""
    owners = owners or {}
    own = str(own_screen_id).upper()
    own_controller = _norm(controller_of(own_save_path)) if own_save_path else ""
    links, gaps = {}, []
    for f in fields:
        name = f["field_name"]
        if not f.get("lookup_source") or not f.get("link_field"):
            continue
        pie_parent = owners.get(str(f.get("fk_table") or "").upper())
        try:
            picker = registry.picker(f)
        except (RegistryError, KeyError) as exc:
            if pie_parent and pie_parent != own:
                links[name] = {"kind": "parent", "parent_screen_id": pie_parent, "source": "pie", "picker_path": None}
            else:
                links[name] = {"kind": "unresolved", "reason": str(exc)}
                gaps.append(gap_record.make(module, own, screen_name, "LINK_WITHOUT_PARENT",
                                            f"Link field with picker '{f.get('lookup_source')}' has no resolvable parent: {exc}",
                                            field=name, source="inferred", suggested_fix="Add the parent screen/table to PIE for this field."))
            continue
        ctrl = _norm(controller_of(picker["path"]))
        if ctrl == own_controller:
            links[name] = {"kind": "own", "picker_path": picker["path"], "source": "inferred_picker"}
            continue
        hit = index.get(ctrl)
        entry = {"picker_path": picker["path"], "picker_display": picker.get("display"), "controller": controller_of(picker["path"])}
        if pie_parent and pie_parent != own:
            entry.update(kind="parent", parent_screen_id=pie_parent, source="pie")
            if hit and hit["screen_id"] != pie_parent:
                gaps.append(gap_record.make(
                    module, own, screen_name, "CONFLICT_PIE_INFERRED",
                    f"PIE says the parent is {pie_parent}, the picker controller {entry['controller']} belongs to {hit['screen_id']}. PIE is used.",
                    field=name, source="inferred", suggested_fix="Confirm which screen is the parent in PIE."))
        elif hit:
            entry.update(kind="parent", parent_screen_id=hit["screen_id"], source="inferred_picker")
            gaps.append(gap_record.make(
                module, own, screen_name, "INFERRED_PARENT",
                f"Parent {hit['screen_name']} inferred from picker {picker['path']}; PIE has no relationship for this field.",
                field=name, severity="info", source="inferred", suggested_fix="Please confirm in PIE."))
        else:
            entry.update(kind="external", external_prefix=prefix_of(picker["path"]), source="inferred_picker")
        links[name] = entry
    return {"links": links, "gaps": gaps}


# ---- runtime wiring (PIE catalog + the frontend service registry) -------------------------------------------------

_registry = None
_cache: dict[str, dict] = {}


async def _shared_registry():
    global _registry
    if _registry is None:
        from service.service_registry import ServiceRegistry
        reg = ServiceRegistry()
        await reg.load_pickers()
        _registry = reg
    return _registry


async def _module_screens(module):
    from service import kms_catalog
    snap = await kms_catalog.get_snapshot()
    return [{"screen_id": f["id"], "screen_name": f.get("screenName") or f.get("name")}
            for f in snap["catalog"]["features"] if str(f.get("moduleId") or "").lower() == module.lower()]


async def resolve_screen(screen_id, module, screen_name, fields) -> dict:
    """Cached per screen. Never raises: without pickers/GitLab it returns no links and says so in the log."""
    key = str(screen_id).upper()
    if key in _cache:
        return _cache[key]
    result = {"links": {}, "gaps": []}
    try:
        from service import relationship_planner
        registry = await _shared_registry()
        screens = await _module_screens(module)
        index = build_index(registry, screens, module)
        owners = await relationship_planner.table_owners()
        try:
            own_path = registry.save_path(screen_name, module)
        except RegistryError:
            own_path = None
        result = resolve_links(fields, key, own_path, registry, index, owners, module=module, screen_name=screen_name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("parent_resolver: %s not resolved (%s); only PIE relationships are used", screen_id, exc)
        return result
    _cache[key] = result
    gap_record.remember(key, "parents", result["gaps"])
    return result


def clear_cache():
    _cache.clear()


async def inferred_dependencies(screen_id) -> list[str]:
    """Parent screen IDs found from the pickers (used by the screen-level plan)."""
    from service.fe_source_service import stage2_enabled
    if not stage2_enabled():
        return []
    info = _cache.get(str(screen_id).upper())
    if not info:
        return []
    return list(dict.fromkeys(l["parent_screen_id"] for l in info["links"].values()
                              if l.get("kind") == "parent" and l.get("source") == "inferred_picker"))


async def annotate(screen_id, module, screen_name, infos):
    """Add parentScreenId / parentField / parentSource / externalController to field infos (camelCase)."""
    from service.fe_source_service import stage2_enabled
    if not stage2_enabled():
        return infos
    fields = [{"field_name": i["name"], "lookup_source": i.get("lookupSource"), "link_field": i.get("linkField"),
               "fk_table": i.get("fkTable")} for i in infos]
    res = await resolve_screen(screen_id, module, screen_name, fields)
    if not res["links"]:
        return infos
    from service import kms_catalog
    out = []
    parent_fields_cache: dict[str, list[dict]] = {}
    for i in infos:
        link = res["links"].get(i["name"])
        i = dict(i)
        if link and link.get("kind") == "parent" and link.get("source") == "inferred_picker":
            psid = link["parent_screen_id"]
            if psid not in parent_fields_cache:
                try:
                    got = await kms_catalog.get_screen_fields(psid)
                    parent_fields_cache[psid] = [{"field_name": x["name"], "primary_key": x.get("primaryKey")} for x in got["fields"]]
                except Exception:  # noqa: BLE001
                    parent_fields_cache[psid] = []
            i["parentScreenId"], i["parentSource"] = psid, "inferred_picker"
            i["parentField"] = parent_field_for(parent_fields_cache[psid], link.get("picker_display"), i["name"])
        elif link and link.get("kind") == "external":
            i["externalController"] = link.get("controller")
        out.append(i)
    return out