"""
LangGraph pipeline for the demo data generator — the per-screen generation
stage.

Why resolution isn't a graph node here: architecture resolution, schema
extraction, and APM schema resolution (Section 3 of the remediation spec)
all need to run across EVERY resolved screen in a request before the
shared cross-screen entity-assignment call can happen (a full-module run
needs to know every screen's picklist fields before it can decide on one
consistent named-entity pool). That's an inherent fan-out-then-join across
screens that a single linear StateGraph doesn't model cleanly, so that
phase runs as plain async calls into Agents/architecture_agent.py,
steps/schema_extraction.py and steps/apm_schema_resolution.py, orchestrated
directly by main.py's /generate handler (each of those pieces still does
its own caching, so repeated screens/requests stay cheap).

What IS a clean, genuinely sequential per-screen pipeline is what happens
once a screen's fields (and APM type hints, and the shared entity map) are
already known: plan which option every row carries, generate rows, check them
against the plan (sending back only the rows that missed), then run the
identifier-dedup safety net. When rows are being ADDED to a screen that already
has data, the state also carries a sample of the existing rows and every
identifier value already used: the agent continues from them and the dedup net
checks against them.
That's what this graph models:

  option_planner            (which real option / parent value each row carries; raises the row count when needed)
      |
  data_generator_agent
      |-- error  --> [END with error]
      |-- review --> option_reviewer  --retry--> regenerate_flagged --> option_reviewer
                         |
                      --dedup--> identifier_dedup
                                     |
                                  [END with result]
"""

import logging

from langgraph.graph import StateGraph, END

from workflow.state import GeneratorState
from workflow.edges import after_generation, after_review
from Agents.data_generator_agent import data_generator_agent_node
from Agents.option_planner_agent import option_planner_node
from Agents.option_reviewer_agent import option_reviewer_node, regenerate_flagged_node
from steps.identifier_dedup import dedup_identifiers

logger = logging.getLogger(__name__)


async def identifier_dedup_node(state: dict) -> dict:
    rows = state.get("generated_rows") or []
    fields = state.get("generated_fields") or []
    before = {id(r): dict(r) for r in rows}
    skip = set(state.get("entity_fields") or [])
    # a planned dropdown / link value (a CurrencyCode combobox) repeats on purpose: never renumber it
    for assigned in (state.get("option_plan") or {}).get("assignments") or []:
        skip.update(assigned)
    deduped = dedup_identifiers(rows, fields, state.get("existing_values"), skip_fields=skip)
    renamed = sum(1 for r in deduped for k, v in r.items() if k in before.get(id(r), {}) and before[id(r)][k] != v)
    return {"generated_rows": deduped, "dedup_renamed": renamed}


async def error_node(state: dict) -> dict:
    error = state.get("generation_error") or "Unknown error in generation pipeline"
    logger.error("error_node: %s", error)
    return {"generation_error": error, "generated_rows": []}


def build_graph() -> StateGraph:
    graph = StateGraph(GeneratorState)

    graph.add_node("option_planner", option_planner_node)
    graph.add_node("data_generator_agent", data_generator_agent_node)
    graph.add_node("option_reviewer", option_reviewer_node)
    graph.add_node("regenerate_flagged", regenerate_flagged_node)
    graph.add_node("identifier_dedup", identifier_dedup_node)
    graph.add_node("error", error_node)

    graph.set_entry_point("option_planner")
    graph.add_edge("option_planner", "data_generator_agent")

    graph.add_conditional_edges(
        "data_generator_agent",
        after_generation,
        {"review": "option_reviewer", "error": "error"},
    )
    graph.add_conditional_edges(
        "option_reviewer",
        after_review,
        {"retry": "regenerate_flagged", "dedup": "identifier_dedup"},
    )
    graph.add_edge("regenerate_flagged", "option_reviewer")

    graph.add_edge("identifier_dedup", END)
    graph.add_edge("error", END)

    return graph.compile()


# Single compiled graph instance reused across requests
generator_graph = build_graph()