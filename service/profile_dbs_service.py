"""
The "Profile DBs" list: every profile with its own database and a short summary of the data inside it.

One call instead of one call per profile. A profile whose database cannot be read (still being created, or in
error) is still listed, with zero counts, so the page can show its status instead of hiding it.
"""

import asyncio
import logging

from service import profiles_service, run_store

logger = logging.getLogger(__name__)

# profile_overview opens the profile's own database; keep the number of databases read at once small.
_CONCURRENCY = 4


async def list_profile_dbs() -> list[dict]:
    profiles = await profiles_service.list_profiles()
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def one(p: dict) -> dict:
        overview = None
        async with gate:
            try:
                overview = await run_store.profile_overview(p["id"])
            except Exception as e:  # one broken profile database must not break the whole list
                logger.warning("Could not read the overview of profile %s: %s", p.get("id"), e)
        totals = (overview or {}).get("totals") or {}
        modules = (overview or {}).get("modules") or []
        return {
            "id": p["id"],
            "name": p.get("name"),
            "description": p.get("description"),
            "status": p.get("status"),
            "db_name": p.get("db_name"),
            "db_status": p.get("db_status"),
            "db_error": p.get("db_error"),
            "created_at": p.get("created_at"),
            "screens_with_data": int(totals.get("screens_with_data") or 0),
            "total_rows": int(totals.get("total_rows") or 0),
            "screen_versions": int(totals.get("screen_versions") or 0),
            "generation_events": int(totals.get("generation_events") or 0),
            "last_generated_at": totals.get("last_generated_at"),
            "modules": [m["module"] for m in modules],
        }

    return list(await asyncio.gather(*(one(p) for p in profiles)))