"""Dashboard summary numbers and recent generation events.

Both read the SUMMARY tables of the main database (ddpa_profile_stats and ddpa_generation_log, filled by
service/stats_service.py), so they cost one or two cheap queries. They no longer open every profile's own database.

Only profiles that still exist are counted. (Generation events of a deleted profile stay in ddpa_generation_log for
the History page, but they are not part of the Dashboard's numbers.)
"""
from service.postgres_client import get_pool

_STATS_SQL = """
SELECT
    (SELECT COUNT(*) FROM ddpa_profiles)                                                         AS total_profiles,
    COALESCE(s.profiles_with_data, 0)                                                            AS profiles_with_data,
    COALESCE(s.screens_with_data, 0)                                                             AS screens_with_data,
    COALESCE(s.total_rows, 0)                                                                    AS total_rows,
    COALESCE(s.rows_all_versions, 0)                                                             AS rows_all_versions,
    COALESCE(s.total_screen_versions, 0)                                                         AS total_screen_versions,
    COALESCE(g.total_runs, 0)                                                                    AS total_runs,
    COALESCE(g.completed_runs, 0)                                                                AS completed_runs,
    COALESCE(g.partial_runs, 0)                                                                  AS partial_runs,
    COALESCE(g.failed_runs, 0)                                                                   AS failed_runs,
    g.avg_seconds                                                                                AS avg_generation_seconds,
    g.last_generated_at                                                                          AS last_generated_at
FROM (
    SELECT COUNT(*) FILTER (WHERE st.screens_with_data > 0)  AS profiles_with_data,
           COALESCE(SUM(st.screens_with_data), 0)            AS screens_with_data,
           COALESCE(SUM(st.total_rows), 0)                   AS total_rows,
           COALESCE(SUM(st.rows_all_versions), 0)            AS rows_all_versions,
           COALESCE(SUM(st.total_screen_versions), 0)        AS total_screen_versions
    FROM ddpa_profile_stats st JOIN ddpa_profiles p ON p.id = st.profile_id
) s,
(
    SELECT COUNT(*)                                          AS total_runs,
           COUNT(*) FILTER (WHERE l.status = 'completed')    AS completed_runs,
           COUNT(*) FILTER (WHERE l.status = 'partial')      AS partial_runs,
           COUNT(*) FILTER (WHERE l.status = 'failed')       AS failed_runs,
           ROUND(AVG(l.duration_seconds)::numeric, 1)::float AS avg_seconds,
           MAX(l.finished_at)                                AS last_generated_at
    FROM ddpa_generation_log l JOIN ddpa_profiles p ON p.id = l.profile_id
) g
"""

# Same field names as the older "stored version" rows the frontend already knows (StoredRun), plus the new ones.
_RECENT_SQL = """
SELECT l.run_id AS id, l.profile_id, p.name AS profile_name,
       l.seq_no, l.seq_no AS version_no,
       (l.seq_no = (SELECT MAX(x.seq_no) FROM ddpa_generation_log x WHERE x.profile_id = l.profile_id)) AS is_current,
       (l.mode = 'add') AS top_up, l.mode, l.status,
       l.domain, NULL::text AS subdomain, l.geography, NULL::text AS resolved_geography, NULL::text AS catalog_version,
       NULL::text AS seed, l.target_name, NULL::text AS note,
       l.started_at, l.finished_at, COALESCE(l.finished_at, l.started_at) AS last_activity,
       l.duration_seconds,
       l.screens_total AS screens, l.screens_ok AS ok_screens, l.screens_failed AS error_screens,
       l.screens_new_version, l.screens_appended, l.screens_reused,
       l.rows_added AS row_count
FROM ddpa_generation_log l JOIN ddpa_profiles p ON p.id = l.profile_id
ORDER BY COALESCE(l.finished_at, l.started_at) DESC NULLS LAST, l.id DESC
LIMIT $1
"""


_PER_PROFILE_SQL = """
SELECT st.profile_id, st.screens_with_data, st.total_rows, st.rows_all_versions, st.total_screen_versions,
       st.generation_events, st.last_generated_at, st.last_status
FROM ddpa_profile_stats st JOIN ddpa_profiles p ON p.id = st.profile_id
ORDER BY p.created_at
"""


async def get_stats() -> dict:
    """total_runs / completed / partial / failed = generation events; total_rows = rows in the CURRENT data of every
    profile; rows_all_versions also counts the older versions that are kept. `profiles` holds the same numbers per
    profile (for the profile cards)."""
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(_STATS_SQL)
        per_profile = await conn.fetch(_PER_PROFILE_SQL)
    d = dict(row)
    d["profiles"] = [dict(r) for r in per_profile]
    for k in ("total_profiles", "profiles_with_data", "screens_with_data", "total_rows", "rows_all_versions",
              "total_screen_versions", "total_runs", "completed_runs", "partial_runs", "failed_runs"):
        d[k] = int(d[k] or 0)
    return d


async def get_recent_runs(limit: int = 5) -> list[dict]:
    """Generation events of all profiles, most recent first."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(_RECENT_SQL, int(limit))
    return [dict(r) for r in rows]