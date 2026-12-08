from fastapi import APIRouter, HTTPException

from service import kms_catalog, kms_screen_detail, kms_coverage, screen_features

router = APIRouter(prefix="/kms", tags=["kms"])


@router.get("/health", summary="Is the KMS (Qdrant) collection reachable?")
async def kms_health():
    return await kms_catalog.health()


@router.get("/catalog", summary="Product > Module > Capability > Feature tree, straight from KMS")
async def kms_catalog_tree(refresh: bool = False):
    try:
        snap = await kms_catalog.get_snapshot(force=refresh)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KMS unavailable: {e}")
    return snap["catalog"]


@router.get("/relationships", summary="Entities + relationships derived from KMS field data")
async def kms_relationships(module: str | None = None, min_confidence: float = 0.0, refresh: bool = False):
    try:
        snap = await kms_catalog.get_snapshot(force=refresh)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KMS unavailable: {e}")
    return kms_catalog.filter_relationships(snap["relationships"], module, min_confidence)


@router.get("/screens/{screen_id}/fields", summary="Fields KMS holds for one screen (what /generate will use)")
async def kms_screen_fields(screen_id: str, detail: bool = False):
    """detail=true also returns what was dropped (audit columns, grid/joined-table columns) and why,
    plus each kept field's table/column/type -- use it to check KMS field data before a run."""
    try:
        hit = await kms_catalog.lookup_screen(screen_id)
        if hit is None:
            raise HTTPException(status_code=404, detail=f"'{screen_id}' is not a screen in KMS")
        info = await kms_catalog.get_screen_fields(hit["screen_id"])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KMS unavailable: {e}")
    names = [f["name"] for f in info["fields"]]
    if not detail:
        return {"screen": hit, "fields": names}
    return {"screen": hit, "fields": names, "basis": info.get("basis"), "mainTable": info["mainTable"],
            "totalInKms": info["totalInKms"], "kept": info["fields"], "dropped": info["dropped"]}


@router.get("/modules", summary="Every KMS module code and the APM module it resolves to")
async def kms_modules():
    """matchedBy = alias | exact | fuzzy | none. For 'none', /generate relies on the LLM fallback;
    add the code to localedata/module_aliases.json to make it deterministic."""
    try:
        return {"modules": await kms_catalog.module_report()}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KMS unavailable: {e}")


@router.get("/screens-with-fields", summary="Which screens have field data in KMS (these generate without GitLab)")
async def kms_screens_with_fields():
    """{screens: {SCREEN_ID: number of field records}}. A screen missing here has no KMS field data."""
    try:
        counts = await kms_catalog.screens_with_fields()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KMS unavailable: {e}")
    return {"count": len(counts), "screens": counts}


@router.get("/screens/{screen_id}/detail", summary="Everything KMS holds for ONE screen (fields, sections, endpoints, relationships, guides)")
async def kms_screen_detail_route(screen_id: str, refresh: bool = False):
    """Read when a screen is opened. Aliases of the screen are included. 404 if the screen is not in KMS."""
    try:
        detail = await kms_screen_detail.get_screen_detail(screen_id, force=refresh)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KMS unavailable: {e}")
    if detail is None:
        raise HTTPException(status_code=404, detail=f"'{screen_id}' is not a screen in KMS")
    return detail


@router.get("/screens/{screen_id}/features", summary="The ways the demo data of ONE screen can vary (combinations, cases, formats), from PIE and optionally AI")
async def kms_screen_features(screen_id: str, refresh: bool = False, ai: bool = False):
    """Rule-based features are always returned (worked out from what PIE holds for the screen).
    ai=true also asks the model for further features and stores them; later calls return the stored ones."""
    try:
        result = await screen_features.get_screen_features(screen_id, force=refresh, ai=ai)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KMS unavailable: {e}")
    if result is None:
        raise HTTPException(status_code=404, detail=f"'{screen_id}' is not a screen in KMS")
    return result


@router.get("/modules/{module}/overview", summary="Module statistics, brochure and capabilities from KMS")
async def kms_module_overview(module: str, refresh: bool = False):
    try:
        return await kms_screen_detail.get_module_overview(module, force=refresh)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"KMS unavailable: {e}")


@router.get("/coverage", summary="How many screens have generated data, per module and per profile")
async def kms_coverage_overview(refresh: bool = False):
    """Counted live from the profile databases against the KMS catalog. Nothing extra is stored."""
    try:
        return await kms_coverage.get_coverage(force=refresh)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Coverage unavailable: {e}")


@router.get("/coverage/modules/{module}", summary="Every screen of one module with the profiles that hold data for it")
async def kms_coverage_module(module: str, refresh: bool = False):
    try:
        detail = await kms_coverage.get_module_coverage(module, force=refresh)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Coverage unavailable: {e}")
    if detail is None:
        raise HTTPException(status_code=404, detail=f"'{module}' is not a module in KMS")
    return detail