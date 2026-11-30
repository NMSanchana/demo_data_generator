"""Reads the generation events mirrored into the main database (ddpa_generation_log) for the History page and for a
profile's Activity tab. One query on one table: no profile database is opened.

Events of a deleted profile are included (the log is kept on purpose); `profile_deleted` tells them apart so the
page does not link to a profile that is gone.
"""
from datetime import datetime
from typing import Any

from service.postgres_client import get_pool

_SELECT = """
SELECT l.id, l.run_id, l.profile_id, COALESCE(p.name, l.profile_name, l.profile_id) AS profile_name,
       (p.id IS NULL) AS profile_deleted,
       l.seq_no, l.mode, l.status, l.screens_total, l.screens_ok, l.screens_failed, l.screens_new_version,
       l.screens_appended, l.screens_reused, l.rows_added, l.duration_seconds, l.target_name, l.domain, l.geography,
       l.started_at, l.finished_at, COALESCE(l.finished_at, l.started_at) AS at, l.summary
FROM ddpa_generation_log l LEFT JOIN ddpa_profiles p ON p.id = l.profile_id
"""

_COUNT = "SELECT COUNT(*) FROM ddpa_generation_log l LEFT JOIN ddpa_profiles p ON p.id = l.profile_id"


def _where(profile_id: str | None, status: str | None, mode: str | None, q: str | None,
           date_from: datetime | None, date_to: datetime | None) -> tuple[str, list[Any]]:
    conds: list[str] = []
    args: list[Any] = []

    def add(sql: str, value: Any) -> None:
        args.append(value)
        conds.append(sql.replace("?", f"${len(args)}"))

    if profile_id:
        add("l.profile_id = ?", profile_id)
    if status:
        add("l.status = ?", status)
    if mode:
        add("l.mode = ?", mode)
    if q and q.strip():
        add(
            "position(?::text in lower(coalesce(p.name, l.profile_name, '') || ' ' || coalesce(l.target_name, '') || ' ' || "
            "coalesce(l.domain, '') || ' ' || coalesce(l.geography, '') || ' ' || l.summary::text)) > 0",
            q.strip().lower(),
        )
    if date_from is not None:
        add("COALESCE(l.finished_at, l.started_at) >= ?", date_from)
    if date_to is not None:
        add("COALESCE(l.finished_at, l.started_at) <= ?", date_to)
    return (" WHERE " + " AND ".join(conds)) if conds else "", args


async def list_generations(*, profile_id: str | None = None, status: str | None = None, mode: str | None = None,
                           q: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None,
                           limit: int = 50, offset: int = 0) -> list[dict]:
    """Generation events, newest first."""
    where, args = _where(profile_id, status, mode, q, date_from, date_to)
    limit, offset = max(1, min(int(limit), 500)), max(0, int(offset))
    sql = f"{_SELECT}{where} ORDER BY COALESCE(l.finished_at, l.started_at) DESC NULLS LAST, l.id DESC LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}"
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(sql, *args, limit, offset)
    return [dict(r) for r in rows]


async def count_generations(*, profile_id: str | None = None, status: str | None = None, mode: str | None = None,
                            q: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None) -> int:
    where, args = _where(profile_id, status, mode, q, date_from, date_to)
    async with get_pool().acquire() as conn:
        return int(await conn.fetchval(f"{_COUNT}{where}", *args) or 0)