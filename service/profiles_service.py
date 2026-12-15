"""CRUD for profiles and applicability rules.

Every change is written to the change history (service/audit_service.py) in the SAME transaction as the change, so
the history can never disagree with the data.
"""
import logging

from service import audit_service, profile_db
from service.postgres_client import get_pool

logger = logging.getLogger(__name__)

class ProfileDatabaseError(Exception):
    """The profile's database could not be dropped, so the profile was NOT deleted (nothing is left half-deleted)."""


PROFILE_FIELDS = ("name", "description", "status", "selections", "overrides")
APPLICABILITY_LABELS = {"critical": "Critical", "optional": "Optional", "not_applicable": "Not applicable"}
MAX_LISTED = 50  # most ids kept in an entry's meta


def _label(a: str | None) -> str:
    return APPLICABILITY_LABELS.get(a or "", a or "?")


# ── Profiles ──────────────────────────────────────────────────────────────────

async def list_profiles() -> list[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM ddpa_profiles ORDER BY created_at")
        return [dict(r) for r in rows]


async def get_profile(profile_id: str) -> dict | None:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM ddpa_profiles WHERE id = $1", profile_id)
        return dict(row) if row else None


async def bind_apm_target(profile_id: str, context: dict) -> dict:
    """First connected run claims the target; later runs cannot silently move it."""
    binding = {"api_host": str(context.get("api_host") or "").strip().rstrip("/").lower(),
               "database": str(context.get("database") or "").strip().casefold()}
    if not all(binding.values()):
        raise ValueError("Connect to a named APM database before generating")
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", 7_411_004)
            row = await conn.fetchrow("SELECT apm_binding FROM ddpa_profiles WHERE id=$1 FOR UPDATE", profile_id)
            if row is None:
                raise ValueError("Save the profile before connecting its ERP database")
            if row["apm_binding"] and row["apm_binding"] != binding:
                raise ValueError("This profile is bound to another APM server/database. Reconnect to its original target.")
            other = await conn.fetchval(
                "SELECT id FROM ddpa_profiles WHERE apm_binding=$1::jsonb AND id<>$2", binding, profile_id)
            if other:
                raise ValueError("This ERP database already belongs to another profile. Choose a separate target database.")
            await conn.execute("UPDATE ddpa_profiles SET apm_binding=$2::jsonb WHERE id=$1", profile_id, binding)
    return binding


def _snapshot(row: dict | None) -> dict | None:
    return None if row is None else {k: row.get(k) for k in PROFILE_FIELDS}


def _describe_profile_change(old: dict, new: dict, names: "audit_service.Names") -> tuple[list[str], list[str]]:
    """(changed field names, readable parts) for an update of a profile."""
    changed: list[str] = []
    parts: list[str] = []
    if old["name"] != new["name"]:
        changed.append("name")
        parts.append(f"renamed from '{old['name']}'")
    if (old.get("description") or "") != (new.get("description") or ""):
        changed.append("description")
        parts.append("description changed")
    if old.get("status") != new.get("status"):
        changed.append("status")
        parts.append(f"status {old.get('status')} \u2192 {new.get('status')}")

    old_sel, new_sel = old.get("selections") or {}, new.get("selections") or {}
    if old_sel != new_sel:
        changed.append("selections")
        for dim in sorted(set(old_sel) | set(new_sel)):
            a, b = old_sel.get(dim), new_sel.get(dim)
            if a == b:
                continue
            d = names.dimension(dim)
            if a is None:
                parts.append(f"{d}: set to {names.value(b)}")
            elif b is None:
                parts.append(f"{d}: cleared (was {names.value(a)})")
            else:
                parts.append(f"{d}: {names.value(a)} \u2192 {names.value(b)}")

    old_ov, new_ov = old.get("overrides") or {}, new.get("overrides") or {}
    if old_ov != new_ov:
        changed.append("overrides")
        added = [k for k in new_ov if k not in old_ov]
        removed = [k for k in old_ov if k not in new_ov]
        modified = [k for k in new_ov if k in old_ov and old_ov[k] != new_ov[k]]
        bits = []
        if added:
            bits.append(f"{len(added)} added")
        if modified:
            bits.append(f"{len(modified)} changed")
        if removed:
            bits.append(f"{len(removed)} removed")
        parts.append("manual overrides: " + ", ".join(bits))
    return changed, parts


async def upsert_profile(p: dict) -> dict:
    """Create or update a profile. `p` may carry an optional "context" (readable names, see audit_service.Names)."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old_row = await conn.fetchrow("SELECT * FROM ddpa_profiles WHERE id = $1 FOR UPDATE", p["id"])
            row = await conn.fetchrow("""
                INSERT INTO ddpa_profiles (id, name, description, status, selections, overrides, updated_at)
                VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    name            = EXCLUDED.name,
                    description     = EXCLUDED.description,
                    status          = EXCLUDED.status,
                    selections      = EXCLUDED.selections,
                    overrides       = EXCLUDED.overrides,
                    updated_at      = NOW()
                RETURNING *, (xmax = 0) AS inserted
            """,
            p["id"], p["name"], p.get("description", ""),
            p.get("status", "draft"),
            p.get("selections", {}),
            p.get("overrides", {}),
            )
            result = dict(row)
            inserted = bool(result.get("inserted"))
            new_snap = _snapshot(result)

            if inserted:
                n_sel, n_ov = len(new_snap["selections"] or {}), len(new_snap["overrides"] or {})
                await audit_service.log(
                    conn=conn, entity_type="profile", action="created", profile_id=result["id"],
                    entity_id=result["id"], entity_name=result["name"],
                    summary=f"Created profile '{result['name']}' with {n_sel} dimension selection(s)"
                            + (f" and {n_ov} manual override(s)." if n_ov else "."),
                    after=new_snap,
                )
            else:
                old_snap = _snapshot(dict(old_row)) if old_row else None
                if old_snap is not None:
                    names = await audit_service.load_names(conn, p.get("context"))
                    changed, parts = _describe_profile_change(old_snap, new_snap, names)
                    if changed:  # the page saves on every edit: an unchanged save leaves no history entry
                        await audit_service.log(
                            conn=conn, entity_type="profile", action="updated", profile_id=result["id"],
                            entity_id=result["id"], entity_name=result["name"],
                            summary=f"Updated profile '{result['name']}': " + "; ".join(parts) + ".",
                            before=old_snap, after=new_snap, meta={"changed": changed},
                        )

    # A brand-new profile gets its own database right away. Later edits never re-create it (the page saves
    # on every change); a failure is recorded on the profile (db_status='error') and never blocks the save.
    result.pop("inserted", None)
    if inserted:
        await profile_db.ensure_profile_db(result["id"])
        refreshed = await get_profile(result["id"])
        if refreshed:
            result = refreshed
    return result


async def delete_profile(profile_id: str) -> bool:
    """Delete the profile AND drop its database with every version in it.

    The database is dropped FIRST. If that fails, ProfileDatabaseError is raised and the profile is left as it was,
    so nothing is orphaned and the user can simply try again. Only once the database is gone does ONE transaction of
    the main database remove the profile row, its summary row and write a history entry. The generation events
    already mirrored into ddpa_generation_log are kept on purpose, so History still shows what happened.
    Returns False when the profile does not exist."""
    existing = await get_profile(profile_id)
    if existing is None:
        return False
    db_name = existing.get("db_name") or profile_db.db_name_for(profile_id)

    pool = get_pool()
    async with pool.acquire() as conn:
        shared = await conn.fetchval("SELECT 1 FROM ddpa_profiles WHERE db_name = $1 AND id <> $2", db_name, profile_id)

    if shared:
        # never drop a database that another profile still points at
        logger.warning("profile_db: %s is also used by another profile; not dropping it", db_name)
    else:
        try:
            await profile_db.drop_database(db_name)
        except Exception as e:  # noqa: BLE001
            logger.exception("profile_db: could not drop %s while deleting profile %s", db_name, profile_id)
            raise ProfileDatabaseError(f"The database {db_name} could not be deleted, so the profile was kept. {e}") from e

    async with pool.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute("DELETE FROM ddpa_profiles WHERE id = $1", profile_id)
            if result != "DELETE 1":
                return False
            await conn.execute("DELETE FROM ddpa_profile_stats WHERE profile_id = $1", profile_id)
            await audit_service.log(
                conn=conn, entity_type="profile", action="deleted", profile_id=profile_id,
                entity_id=profile_id, entity_name=existing.get("name"),
                summary=f"Deleted profile '{existing.get('name') or profile_id}' and its database.",
                before=_snapshot(existing) | {"id": profile_id},
                meta={"db_name": db_name},
            )
    return True


class DatabaseRenameError(Exception):
    """The database could not be renamed right now (a generation is running, the name is taken, the server refused).
    `status` is the HTTP status the router answers with."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


async def rename_profile_db(profile_id: str, wanted: str) -> dict:
    """Rename the profile's PostgreSQL database for real and store the new name on the profile.

    Nothing is copied: the database is renamed in place, so every screen version and row stays. Refused while a
    generation of this profile is running, when the name is not allowed, or when another profile or database already
    uses it. If the name cannot be saved after the rename, the rename is undone, so the profile never points at a
    database that is not there. Returns the profile's database info (db_name, db_status ...)."""
    from service import job_store  # local import: job_store does not need this module

    existing = await get_profile(profile_id)
    if existing is None:
        raise DatabaseRenameError("Profile not found", 404)
    old = existing.get("db_name")
    if not old or existing.get("db_status") != "ready":
        raise DatabaseRenameError("This profile has no ready database yet. Create it first, then rename it.", 409)
    try:
        new = profile_db.full_name_from_input(wanted)
    except profile_db.DatabaseNameError as e:
        raise DatabaseRenameError(str(e), 400) from e
    if new == old:
        return {k: existing.get(k) for k in ("id", "db_name", "db_status", "db_error", "db_created_at", "current_version")}
    if job_store.active_job(profile_id) is not None:
        raise DatabaseRenameError("A generation for this profile is running. Wait for it to finish or stop it, then rename.", 409)

    pool = get_pool()
    async with pool.acquire() as conn:
        if await conn.fetchval("SELECT 1 FROM ddpa_profiles WHERE db_name = $1 AND id <> $2", new, profile_id):
            raise DatabaseRenameError(f"Another profile already uses the database name {new}. Choose another name.", 409)

    try:
        await profile_db.rename_database(old, new)
    except profile_db.DatabaseNameError as e:
        raise DatabaseRenameError(str(e), 409) from e
    except Exception as e:  # noqa: BLE001
        logger.exception("profile_db: could not rename %s to %s for profile %s", old, new, profile_id)
        raise DatabaseRenameError(f"The database was not renamed and still has its old name. {e}", 500) from e

    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE ddpa_profiles SET db_name = $2 WHERE id = $1", profile_id, new)
                await audit_service.log(
                    conn=conn, entity_type="profile", action="updated", profile_id=profile_id,
                    entity_id=profile_id, entity_name=existing.get("name"),
                    summary=f"Renamed the database of '{existing.get('name') or profile_id}' from {old} to {new}.",
                    before={"db_name": old}, after={"db_name": new}, meta={"db_name": new, "previous_db_name": old},
                )
    except Exception as e:  # noqa: BLE001 -- keep the profile and the server in step
        logger.exception("profile_db: renamed %s to %s but could not save it; renaming back", old, new)
        try:
            await profile_db.rename_database(new, old)
        except Exception:  # noqa: BLE001
            logger.exception("profile_db: COULD NOT RENAME %s BACK TO %s", new, old)
            raise DatabaseRenameError(
                f"The database is now called {new} but the profile still says {old}. Please contact the administrator.", 500
            ) from e
        raise DatabaseRenameError(f"The name could not be saved, so the database keeps its old name {old}. {e}", 500) from e

    updated = await get_profile(profile_id) or {}
    return {k: updated.get(k) for k in ("id", "db_name", "db_status", "db_error", "db_created_at", "current_version")}


# ── Rules ─────────────────────────────────────────────────────────────────────

async def list_rules() -> list[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM ddpa_rules ORDER BY created_at")
        return [dict(r) for r in rows]


def _rule_text(names: "audit_service.Names", feature_id: str, dimension_id: str, value_id: str, applicability: str) -> str:
    return (f"{names.feature(feature_id)} is {_label(applicability)} for "
            f"{names.dimension(dimension_id)} = {names.value(value_id)}")


async def upsert_rule(r: dict) -> dict:
    """Create or update one rule. `r` may carry an optional "context" with readable names."""
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow("SELECT * FROM ddpa_rules WHERE id = $1 FOR UPDATE", r["id"])
            row = await conn.fetchrow("""
                INSERT INTO ddpa_rules (id, feature_id, dimension_id, value_id, applicability)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (id) DO UPDATE SET
                    feature_id   = EXCLUDED.feature_id,
                    dimension_id = EXCLUDED.dimension_id,
                    value_id     = EXCLUDED.value_id,
                    applicability = EXCLUDED.applicability
                RETURNING *
            """,
            r["id"], r["featureId"], r["dimensionId"], r["valueId"], r["applicability"],
            )
            if old is None or old["applicability"] != row["applicability"]:
                names = await audit_service.load_names(conn, r.get("context"))
                text = _rule_text(names, row["feature_id"], row["dimension_id"], row["value_id"], row["applicability"])
                await audit_service.log(
                    conn=conn, entity_type="rule", action="created" if old is None else "updated",
                    entity_id=row["id"], entity_name=names.feature(row["feature_id"]),
                    summary=("Rule added: " if old is None else "Rule changed: ") + text
                            + ("" if old is None else f" (was {_label(old['applicability'])})") + ".",
                    before=None if old is None else dict(old), after=dict(row),
                    meta={"feature_id": row["feature_id"], "dimension_id": row["dimension_id"], "value_id": row["value_id"]},
                )
            return dict(row)


async def delete_rule(rule_id: str, context: dict | None = None) -> bool:
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetchrow("SELECT * FROM ddpa_rules WHERE id = $1 FOR UPDATE", rule_id)
            result = await conn.execute("DELETE FROM ddpa_rules WHERE id = $1", rule_id)
            if result != "DELETE 1" or old is None:
                return False
            names = await audit_service.load_names(conn, context)
            await audit_service.log(
                conn=conn, entity_type="rule", action="deleted", entity_id=rule_id,
                entity_name=names.feature(old["feature_id"]),
                summary="Rule removed: " + _rule_text(names, old["feature_id"], old["dimension_id"], old["value_id"], old["applicability"]) + ".",
                before=dict(old),
                meta={"feature_id": old["feature_id"], "dimension_id": old["dimension_id"], "value_id": old["value_id"]},
            )
            return True


def _group_text(names: "audit_service.Names", groups: dict[tuple[str, str], int]) -> str:
    """'Industry = Manufacturing' for one dimension value, or 'N dimension values' for several."""
    if len(groups) == 1:
        (dim, val), = groups.keys()
        return f"{names.dimension(dim)} = {names.value(val)}"
    return f"{len(groups)} dimension values"


async def upsert_rules_bulk(rules: list[dict], context: dict | None = None) -> int:
    """Insert/update many rules in ONE transaction (used by the bulk rule builder), with one history entry that
    says how many were new, changed or already the same.
    Rule ids are deterministic (rule-<feature>-<dimension>-<value>) so re-applying the same
    scope updates rows instead of duplicating them."""
    if not rules:
        return 0
    rows = [(r["id"], r["featureId"], r["dimensionId"], r["valueId"], r["applicability"]) for r in rules]
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            existing = {
                r["id"]: r["applicability"]
                for r in await conn.fetch("SELECT id, applicability FROM ddpa_rules WHERE id = ANY($1::text[])", [x[0] for x in rows])
            }
            await conn.executemany("""
                INSERT INTO ddpa_rules (id, feature_id, dimension_id, value_id, applicability)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (id) DO UPDATE SET
                    feature_id    = EXCLUDED.feature_id,
                    dimension_id  = EXCLUDED.dimension_id,
                    value_id      = EXCLUDED.value_id,
                    applicability = EXCLUDED.applicability
            """, rows)

            created = sum(1 for x in rows if x[0] not in existing)
            updated = sum(1 for x in rows if x[0] in existing and existing[x[0]] != x[4])
            same = len(rows) - created - updated
            by_app: dict[str, int] = {}
            groups: dict[tuple[str, str], int] = {}
            for _id, _f, dim, val, app in rows:
                by_app[app] = by_app.get(app, 0) + 1
                groups[(dim, val)] = groups.get((dim, val), 0) + 1
            names = await audit_service.load_names(conn, context)
            apps = ", ".join(f"{_label(a)} \u00d7{n}" for a, n in sorted(by_app.items()))
            detail = ", ".join(x for x in (f"{created} new" if created else "", f"{updated} changed" if updated else "",
                                           f"{same} already the same" if same else "") if x)
            await audit_service.log(
                conn=conn, entity_type="rules_bulk", action="applied",
                entity_id=f"{len(groups)}-values", entity_name=_group_text(names, groups),
                summary=f"Applied {len(rows)} rule(s) for {_group_text(names, groups)}: {apps} ({detail}).",
                meta={
                    "count": len(rows), "created": created, "updated": updated, "unchanged": same,
                    "by_applicability": by_app,
                    "targets": [{"dimension_id": d, "value_id": v, "count": n} for (d, v), n in list(groups.items())[:MAX_LISTED]],
                    "feature_ids": [x[1] for x in rows][:MAX_LISTED],
                },
            )
    return len(rows)


async def delete_rules_bulk(rule_ids: list[str], context: dict | None = None) -> int:
    if not rule_ids:
        return 0
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            old = await conn.fetch("SELECT * FROM ddpa_rules WHERE id = ANY($1::text[])", rule_ids)
            result = await conn.execute("DELETE FROM ddpa_rules WHERE id = ANY($1::text[])", rule_ids)
            deleted = int(result.split()[-1])
            if deleted:
                names = await audit_service.load_names(conn, context)
                groups: dict[tuple[str, str], int] = {}
                by_app: dict[str, int] = {}
                for r in old:
                    groups[(r["dimension_id"], r["value_id"])] = groups.get((r["dimension_id"], r["value_id"]), 0) + 1
                    by_app[r["applicability"]] = by_app.get(r["applicability"], 0) + 1
                apps = ", ".join(f"{_label(a)} \u00d7{n}" for a, n in sorted(by_app.items()))
                await audit_service.log(
                    conn=conn, entity_type="rules_bulk", action="removed",
                    entity_id=f"{len(groups)}-values", entity_name=_group_text(names, groups) if groups else None,
                    summary=f"Removed {deleted} rule(s)" + (f" for {_group_text(names, groups)}" if groups else "")
                            + (f": {apps}." if apps else "."),
                    meta={
                        "count": deleted, "by_applicability": by_app,
                        "targets": [{"dimension_id": d, "value_id": v, "count": n} for (d, v), n in list(groups.items())[:MAX_LISTED]],
                        "feature_ids": [r["feature_id"] for r in old][:MAX_LISTED],
                    },
                )
            return deleted
