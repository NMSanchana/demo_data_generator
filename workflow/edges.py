"""
LangGraph edge conditions for the per-screen generation pipeline.

Pipeline:
  option_planner -> data_generator_agent -> option_reviewer <-> regenerate_flagged -> identifier_dedup -> END
"""

import logging

logger = logging.getLogger(__name__)


def after_generation(state: dict) -> str:
    """
    After the data generator agent: proceed to the option reviewer only
    if we have rows. Otherwise route to the error terminal.
    """
    if state.get("generation_error") or not state.get("generated_rows"):
        logger.warning(
            "after_generation: routing to error — generation_error=%r, rows=%d",
            state.get("generation_error"),
            len(state.get("generated_rows") or []),
        )
        return "error"
    return "review"


def after_review(state: dict) -> str:
    """After the option reviewer: send flagged rows back to the generator, or finish with the dedup safety net."""
    return "retry" if state.get("review_retry") and state.get("flagged_rows") else "dedup"