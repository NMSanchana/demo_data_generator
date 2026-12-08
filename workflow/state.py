from typing import TypedDict


class GeneratorState(TypedDict, total=False):
    # --- Inputs (filled in by main.py before invoking the graph) ---
    module:    str
    screen:    str
    domain:    str | None
    subdomain: str | None
    geography: str | None            # free text as typed by the user ("Singanallur"),
                                      # or -- for every screen after the first in a
                                      # full-module request -- the already-resolved
                                      # place from the first screen's generation call
                                      # (see geography_already_resolved below and
                                      # Agents/data_generator_agent.py's module docstring)
    geography_already_resolved: bool  # False for the first screen (geography is raw
                                      # user text, the agent must resolve it itself);
                                      # True for every later screen in the same
                                      # request (geography is already a resolved place,
                                      # reuse it as-is instead of re-resolving)
    row_count: int | None            # rows asked for; None = Auto (the Option Planner sets the final number)
    volume_mode: str                 # "at_least" (default) | "auto" | "exact": how row_count is read (service/volume_planner.py)
    case_floor: int                  # auto mode: extra floor from the screen's feature catalog (hierarchy, name styles)
    case_text: str
    volume: dict                     # the volume decision {rows, requested, mode, need, reason, ...}, set by the Option Planner

    # The profile's dimensions, read once per request by Agents/dimension_brief_agent.py: what every pick means for the
    # data, the facts the picks agree on and which pick wins a disagreement. None when the profile has no picks.
    dimension_brief: dict | None
    # The same dimensions as plain rules (service/locale_rules.py): the profile's currency, languages, country, size.
    profile_rules: dict | None
    # {value of a currency-master cell: ISO code}, so a currency link holding a code like "CUR-002" is understood.
    currency_aliases: dict

    # Already-resolved by the pre-pass in main.py (architecture_agent +
    # schema_extraction step) -- this graph does not re-resolve or
    # re-extract.
    generated_fields: list[dict]

    # Already-resolved by steps/apm_schema_resolution.py -- {} if APM
    # resolution failed for this screen (generation still proceeds).
    apm_type_hints: dict

    # Relationship-based generation: {field_name: [allowed values]} for fields that point at another
    # screen already generated (or stored) -- the field may only use these values. {} if none.
    parent_values: dict

    # Built once per request (main.py) across every resolved screen's
    # picklist fields -- {} if there were no picklist fields anywhere.
    entity_assignment_map: dict

    # "Add rows" to a screen that already has data (all absent otherwise):
    existing_rows:    list[dict]            # a bounded sample of the rows already stored (first and latest ones)
    existing_total:   int                   # how many rows the stored version has in all
    existing_version: int | None            # which version of the screen the rows are being added to
    existing_values:  dict                  # {field name: [every value already used]} for identifier and name fields

    # Option planning (Agents/option_planner_agent.py): hierarchy fields that point at this same screen
    # ({field: the field holding the value it shows}), and, for a fixed master set (the currency master), its records.
    self_parent_fields: dict
    seed_rows: list[dict]

    # The connected universe (service/entity_registry.py): fields of this screen that refer to a shared entity (employee,
    # customer, branch ...). entity_bindings = the groups of fields, entity_pool = the records they may use, entity_master =
    # {"type", "skip_keys"} when this screen IS the master of one kind, entity_fields = every bound field name.
    # entity_assignments (output) = the record values each row carries. All empty when the screen refers to no entity.
    entity_bindings:    list[dict]
    entity_pool:        dict
    entity_master:      dict | None
    entity_fields:      list[str]
    entity_assignments: list[dict]

    # Option Planner output: per-row assignment of real options / parent values, and the (possibly raised) row count.
    option_plan:    dict | None
    review_round:   int
    review_retry:   bool
    flagged_rows:   list[int]
    option_notes:   list[str]         # lines shown under the screen: rows raised, "Nature 6/6", anything not covered
    option_coverage: list[dict]

    # --- Data generator agent outputs ---
    generated_rows:      list[dict]
    generation_batches:  list[int]    # rows returned by each LLM batch, e.g. [5, 5, 3]
    dedup_renamed:       int          # identifier values renamed because they were duplicates
    resolved_geography:  str | None   # what geography text was resolved to, e.g.
                                      # "Tamil Nadu, India" -- None if geography was
                                      # disabled/not provided for this screen
    generation_error:    str | None