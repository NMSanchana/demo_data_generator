import logging

from Agents.apm_resolver_agent import resolve_apm_schema

logger = logging.getLogger(__name__)


async def resolve_for_generation(
    module: str,
    screen: str,
    screen_aliases: list[str] | None = None,
    field_hints: list[str] | None = None,
) -> dict:
    result = await resolve_apm_schema(module, screen, screen_aliases=screen_aliases, field_hints=field_hints)
    if not result.get("ok"):
        logger.info("apm_schema_resolution_step: %s/%s not APM-ready: %s", module, screen, result.get("error"))
    return result