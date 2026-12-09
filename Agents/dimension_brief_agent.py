"""Dimension breakdown agent.

Runs ONCE per Generate request, before any row is generated. It reads every dimension the profile has a value for
(Industry, Geography, Company Size, Language & Currency, Statutory Regime, ... and any dimension people created) and
turns them into one short brief that the data generator reads for every screen: what each pick means for the data,
which facts the picks agree on, and which pick wins where two of them disagree.

Why it exists: the data generator only used to know Industry and Geography. The other dimensions never reached it.
Now all of them do, each one weighed the same way. The brief is the one place where that reading happens, so every
screen of the run is generated from the same understanding.

Besides the prose, the brief carries "rules": currency, languages, country, name style and tax id formats as data.
service/locale_rules.merge_rules() puts them under what the picks say directly (the picks always win).

If the model call fails, a plain brief is built from the picks themselves, so generation never stops because of it.
"""
import json
import logging

from Agents.data_generator_agent import _ask_llm_json_cached, _load_prompt

logger = logging.getLogger(__name__)


def _plain_brief(picks: list[dict]) -> dict:
    """Used when the model is not available: the picks, stated as they are, without any interpretation."""
    return {
        "summary": "; ".join(f"{p['name']}: {p['value']}" for p in picks),
        "guidance": [
            {
                "dimension": p["name"],
                "value": p["value"],
                "priority": p.get("priority"),
                "shapes_data_by": p.get("description") or f"Make the data fit {p['name']} = {p['value']}.",
            }
            for p in picks
        ],
        "shared_facts": [],
        "conflicts": [],
        "rules": {},
        "source": "picks",
    }


def _clean_rules(raw) -> dict:
    """The structured rules, keeping only well-formed values."""
    raw = raw if isinstance(raw, dict) else {}

    def text(key: str) -> str:
        value = raw.get(key)
        return value.strip() if isinstance(value, str) else ""

    languages = raw.get("languages") if isinstance(raw.get("languages"), list) else []
    tax_ids = raw.get("tax_ids") if isinstance(raw.get("tax_ids"), list) else []
    return {
        "currency": text("currency").upper(),
        "country": text("country"),
        "name_style": text("name_style")[:300],
        "languages": [x.strip() for x in languages if isinstance(x, str) and x.strip()],
        "tax_ids": [
            {k: str(t.get(k) or "")[:80] for k in ("name", "format", "example")}
            for t in tax_ids if isinstance(t, dict) and t.get("name")
        ][:8],
    }


async def build_dimension_brief(profile_name: str, picks: list[dict], screens: list[str] | None = None) -> dict | None:
    """Return the brief for this request, or None when the profile has no picks (then nothing changes)."""
    picks = [p for p in picks if p.get("name") and p.get("value")]
    if not picks:
        return None
    picks = sorted(picks, key=lambda p: p.get("priority", 99))

    message = "\n".join([
        f"profile: {profile_name}",
        "",
        "dimensions (the profile's picks, highest priority first):",
        json.dumps(
            [{"dimension": p["name"], "description": p.get("description") or "", "value": p["value"], "priority": p.get("priority")} for p in picks]
        ),
        "",
        "screens in this run (a sample, to know what kind of data is coming):",
        json.dumps((screens or [])[:40]),
    ])

    # the same profile, dimensions and screens give the same brief as last time: only a usable answer is remembered
    result = await _ask_llm_json_cached(
        "dimension_brief", _load_prompt("dimension_brief_prompt.txt"), message, temperature=0.3,
        stage="Dimension brief", valid=lambda r: isinstance(r.get("guidance"), list) and bool(r["guidance"]),
    )
    if "error" in result or not isinstance(result.get("guidance"), list) or not result["guidance"]:
        logger.warning("build_dimension_brief: using the plain brief (%s)", result.get("error", "no guidance returned"))
        return _plain_brief(picks)

    brief = {
        "summary": str(result.get("summary") or ""),
        "guidance": [g for g in result["guidance"] if isinstance(g, dict)],
        "shared_facts": [str(x) for x in (result.get("shared_facts") or [])],
        "conflicts": [c for c in (result.get("conflicts") or []) if isinstance(c, (dict, str))],
        "rules": _clean_rules(result.get("rules")),
        "source": "agent",
    }
    # a dimension the model left out still has to reach the generator: add it plainly
    covered = {str(g.get("dimension", "")).strip().lower() for g in brief["guidance"]}
    for p in _plain_brief([p for p in picks if p["name"].strip().lower() not in covered])["guidance"]:
        brief["guidance"].append(p)
    return brief