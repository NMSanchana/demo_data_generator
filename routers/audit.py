"""Change history (audit log) endpoints. The log is written by the backend itself (service/audit_service.py);
these endpoints only read it."""

from datetime import date, datetime, time, timezone

from fastapi import APIRouter, HTTPException, Query

from service import audit_service, generation_log_service

router = APIRouter(prefix="/api/v1/store", tags=["audit"])


def _when(value: str | None, name: str, end_of_day: bool = False) -> datetime | None:
    """'2026-11-28' or a full ISO date-time. A bare date means the start (or, for `to`, the end) of that day, UTC."""
    if not value:
        return None
    try:
        if len(value) == 10:
            return datetime.combine(date.fromisoformat(value), time.max if end_of_day else time.min, tzinfo=timezone.utc)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"'{name}' must be a date (YYYY-MM-DD) or an ISO date-time")


@router.get("/GetAuditLog")
async def get_audit_log(
    profile_id: str | None = None,
    entity_type: str | None = None,
    action: str | None = None,
    exclude_action: str | None = None,
    q: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Change history, newest first: {"items": [...], "total": n, "limit", "offset"} (total ignores limit/offset)."""
    filters = dict(
        profile_id=profile_id, entity_type=entity_type, action=action, exclude_action=exclude_action, q=q,
        date_from=_when(from_, "from"), date_to=_when(to, "to", end_of_day=True),
    )
    items = await audit_service.list_log(**filters, limit=limit, offset=offset)
    total = await audit_service.count_log(**filters)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/GetAuditCount")
async def get_audit_count(
    profile_id: str | None = None,
    entity_type: str | None = None,
    action: str | None = None,
    exclude_action: str | None = None,
    q: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
):
    return {"total": await audit_service.count_log(
        profile_id=profile_id, entity_type=entity_type, action=action, exclude_action=exclude_action, q=q,
        date_from=_when(from_, "from"), date_to=_when(to, "to", end_of_day=True),
    )}


@router.get("/GetGenerationLog")
async def get_generation_log(
    profile_id: str | None = None,
    status: str | None = None,
    mode: str | None = None,
    q: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Generation events (one per Generate click), newest first: {"items", "total", "limit", "offset"}. Each item has
    a per-screen `summary`: [{screen, action, version_no, rows_added, message}]. Includes events of deleted profiles
    (profile_deleted = true)."""
    filters = dict(
        profile_id=profile_id, status=status, mode=mode, q=q,
        date_from=_when(from_, "from"), date_to=_when(to, "to", end_of_day=True),
    )
    items = await generation_log_service.list_generations(**filters, limit=limit, offset=offset)
    total = await generation_log_service.count_generations(**filters)
    return {"items": items, "total": total, "limit": limit, "offset": offset}