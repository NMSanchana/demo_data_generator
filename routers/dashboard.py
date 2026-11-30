import hashlib
import json

from fastapi import APIRouter, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from service import dashboard_service

router = APIRouter(prefix="/api/v1/store", tags=["dashboard"])


def _with_etag(request: Request, data) -> Response:
    """JSON with an ETag. A browser that already has this exact answer gets an empty 304 back, so a refresh that
    finds nothing new costs almost nothing. `private, no-cache` = always ask, but the answer may be reused."""
    body = json.dumps(jsonable_encoder(data), separators=(",", ":")).encode("utf-8")
    etag = '"' + hashlib.sha1(body).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Access-Control-Expose-Headers": "ETag"}
    if etag in [t.strip() for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


@router.get("/GetDashboardStats")
async def get_stats(request: Request):
    """Summary numbers, read from the main database's summary tables (cheap)."""
    return _with_etag(request, await dashboard_service.get_stats())


@router.get("/GetRecentRuns")
async def get_recent_runs(request: Request, limit: int = Query(5, ge=1, le=1000)):
    """Generation events of all profiles, most recent first (summary tables, cheap)."""
    return _with_etag(request, await dashboard_service.get_recent_runs(limit))