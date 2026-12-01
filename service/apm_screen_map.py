"""
Persistent "which APM module really holds this screen's Save endpoint" memory.

The KMS says which module a screen belongs to, but for ~10% of screens (e.g. Role) the Save endpoint actually
lives in another APM module (e.g. Framework). The resolver searches for it ONCE, and the answer is stored here so
every later request, every user, and every server restart reuses it without searching again.

The stored answer is never trusted blindly: Agents/apm_resolver_agent.py re-checks it against the live swagger
and, if the endpoint has moved or vanished, deletes it and searches again.

Shared by everyone (no per-profile / per-user column). Every function is failure-safe: if the database is
unavailable the resolver simply carries on without the memory.
"""

import logging
import re

from service.postgres_client import get_pool

logger = logging.getLogger(__name__)


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


async def get(kms_module: str, screen: str) -> dict | None:
    try:
        async with get_pool().acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM ddpa_apm_screen_map WHERE kms_module_norm = $1 AND screen_norm = $2",
                _norm(kms_module), _norm(screen),
            )
        return dict(row) if row else None
    except Exception as e:  # noqa: BLE001
        logger.warning("apm_screen_map.get failed (continuing without stored mapping): %s", e)
        return None


async def save(
    kms_module: str, screen: str, *, apm_module: str, path_prefix: str, entity: str,
    endpoint_path: str, schema_name: str, confidence: float, matched_by: str,
) -> None:
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ddpa_apm_screen_map
                    (kms_module_norm, screen_norm, kms_module, screen, apm_module, path_prefix, entity,
                     endpoint_path, schema_name, confidence, matched_by, resolved_at, last_verified_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, NOW(), NOW())
                ON CONFLICT (kms_module_norm, screen_norm) DO UPDATE SET
                    kms_module = EXCLUDED.kms_module, screen = EXCLUDED.screen,
                    apm_module = EXCLUDED.apm_module, path_prefix = EXCLUDED.path_prefix,
                    entity = EXCLUDED.entity, endpoint_path = EXCLUDED.endpoint_path,
                    schema_name = EXCLUDED.schema_name, confidence = EXCLUDED.confidence,
                    matched_by = EXCLUDED.matched_by, resolved_at = NOW(), last_verified_at = NOW()
                """,
                _norm(kms_module), _norm(screen), kms_module, screen, apm_module, path_prefix, entity,
                endpoint_path, schema_name, float(confidence), matched_by,
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("apm_screen_map.save failed (mapping not remembered): %s", e)


async def touch(kms_module: str, screen: str) -> None:
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                "UPDATE ddpa_apm_screen_map SET last_verified_at = NOW() WHERE kms_module_norm = $1 AND screen_norm = $2",
                _norm(kms_module), _norm(screen),
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("apm_screen_map.touch failed: %s", e)


async def delete(kms_module: str, screen: str) -> None:
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                "DELETE FROM ddpa_apm_screen_map WHERE kms_module_norm = $1 AND screen_norm = $2",
                _norm(kms_module), _norm(screen),
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("apm_screen_map.delete failed: %s", e)