"""Shared OpenAI client, model name and token counting for every agent.

The key is read from OPENAI_API_KEY and the model from OPENAI_MODEL (both in
.env). Agents import from here instead of each keeping their own copy.

Every chat call goes through `chat()`, which records the tokens OpenAI reports for it (see service/token_usage.py)
against the run (job) that is active, the screen being generated and the step the call belongs to.
"""
import contextvars
import logging
import os
from contextlib import contextmanager

from dotenv import load_dotenv
from openai import AsyncOpenAI

from service.token_usage import TokenTracker

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-4o-mini"

_client: AsyncOpenAI | None = None

# Who a call is counted for. Context variables follow asyncio tasks, so calls made in parallel for different runs or
# screens never mix up.
_tracker: contextvars.ContextVar[TokenTracker | None] = contextvars.ContextVar("llm_tracker", default=None)
_screen: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_screen", default=None)
_stage: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_stage", default=None)

# Calls made outside a run (readiness checks, the data assistant, verify-rows ...) are still counted here.
PROCESS_TOKENS = TokenTracker()

# The step a call belongs to, from the agent module that asks. Used when a caller does not name its step.
_STAGE_BY_MODULE = {
    "Agents.dimension_brief_agent": "Dimension brief",
    "Agents.entity_universe_agent": "Connected universe",
    "Agents.option_planner_agent": "Option planner",
    "Agents.row_verifier_agent": "Row verifier",
    "Agents.feature_discovery_agent": "Feature discovery",
    "Agents.data_assistant_agent": "Data assistant",
    "Agents.apm_resolver_agent": "APM resolver",
    "Agents.architecture_agent": "Architecture",
}


def stage_of_module(module_name: str | None) -> str | None:
    return _STAGE_BY_MODULE.get(module_name or "")


def get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY must be set in .env")
        _client = AsyncOpenAI(api_key=api_key)
    return _client


def get_model() -> str:
    return os.getenv("OPENAI_MODEL", DEFAULT_MODEL)


# ---- who the tokens are counted for ----------------------------------------------------------------------------

def bind_tracker(tracker: TokenTracker | None) -> None:
    """Count every call made from here on (in this task and the tasks it starts) in `tracker`."""
    _tracker.set(tracker)


def set_screen(screen: str | None) -> None:
    """The screen the calls from here on are made for (None = shared by the whole run)."""
    _screen.set(screen)


@contextmanager
def stage(name: str):
    """Force the step name of every call made inside the block (e.g. rows redone after the review)."""
    token = _stage.set(name)
    try:
        yield
    finally:
        _stage.reset(token)


# ---- the one place that talks to OpenAI ------------------------------------------------------------------------

def _cached_tokens(usage) -> int:
    details = getattr(usage, "prompt_tokens_details", None)
    return int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0


async def chat(stage: str | None = None, **kwargs):
    """client.chat.completions.create(**kwargs), with the tokens of the answer recorded."""
    tracker = _tracker.get() or PROCESS_TOKENS
    screen = _screen.get()
    step = _stage.get() or stage or "Other"
    try:
        response = await get_client().chat.completions.create(**kwargs)
    except Exception:
        tracker.record_failure(screen, step)
        raise
    usage = getattr(response, "usage", None)
    if usage is not None:
        tracker.record(screen, step, getattr(usage, "prompt_tokens", 0), _cached_tokens(usage), getattr(usage, "completion_tokens", 0))
    else:
        logger.warning("llm.chat: OpenAI sent no usage for a %s call, its tokens are not counted", step)
    return response