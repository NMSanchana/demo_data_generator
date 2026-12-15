"""
Request and response models for the demo data generator API.

Geography and Domain are both plain free-text strings now, not enums:

- Geography used to be a strict pycountry-backed Continent/Country/State
  struct requiring three dropdowns. It's now whatever the user types --
  "Singanallur", "Tamil Nadu", "near Coimbatore", anything. The LLM itself
  resolves that text to a real place (locality -> district/state ->
  country) as part of the existing data generation call in
  Agents/data_generator_agent.py -- no separate resolution agent, no extra
  LLM call. See that file's resolve-then-generate flow.
- Domain still has a dropdown in the frontend for quick-pick, but the
  backend never enforced a closed enum in the prompt anyway -- the enum
  was only a Pydantic-layer constraint. Dropping it just means someone
  typing a domain that isn't in the dropdown's list flows straight through
  instead of being rejected.
- Subdomain was already free text end-to-end -- unchanged.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


# How a run is meant to work (versions are PER SCREEN, see service/run_store.py):
#   full    -> every screen that applies to the profile; each generated screen gets its next version (v1, v2, ...)
#   partial -> only the screens the user picked; each generated screen gets its next version
#   add     -> adds the new rows to each screen's CURRENT version (no new version number); a screen with no data yet gets v1
GenerationMode = Literal["full", "partial", "add"]

# How the row count is read (service/volume_planner.py). No row count at all always means "auto".
#   at_least  the number is a minimum: more rows are generated when the dropdown combinations need them (default)
#   auto      the agent decides the volume from the screen's combinations
#   exact     exactly that many rows; if the combinations need more, the most representative ones are chosen
VolumeMode = Literal["at_least", "auto", "exact"]


class ProfileMeta(BaseModel):
    """
    Provenance only -- the frontend has already resolved which features are
    critical/optional/N-A for this profile (via its own applicability rules)
    and which of them are selected for this run. The backend does not
    re-derive applicability from this; it's carried through purely so runs
    can be traced back to the profile/run configuration that
    produced them (logging, history, debugging a bad run later).
    """
    id:              str
    name:            str
    top_up:  bool = Field(
        False, description="'Add rows to the existing data instead of creating a new version'. "
                            "The rows are appended to each screen's current version "
                            "(see service/run_store.py). "
                            "Kept for older clients; it is always in step with mode ('add')."
    )
    mode: GenerationMode | None = Field(
        None, description="'full', 'partial' or 'add'. Saved with the run and shown in History."
    )

    @model_validator(mode="after")
    def _sync_mode_and_top_up(self):
        # Older clients only send top_up; newer ones send mode. Keep the two consistent.
        if self.mode is None:
            self.mode = "add" if self.top_up else "partial"
        self.top_up = self.mode == "add"
        return self


class ResolvedFeature(BaseModel):
    """One feature the frontend has already decided to include in this run
    (applicability resolved, any manual override applied)."""
    id:             str = Field(..., description="Feature id from the frontend catalog")
    name:           str = Field(..., description="Feature display name, e.g. 'Customer Master'")
    data_templates: list[str] = Field(
        ..., min_length=1,
        description="The feature's dataTemplates -- a feature can span multiple "
                     "screens/entities (e.g. 'approval_requests' + "
                     "'approval_steps'). Each one is resolved to a real "
                     "module+screen independently. See "
                     "service/feature_resolver.py for how that resolution "
                     "happens (KMS first, then a manual mapping, until KMS "
                     "has real data)."
    )
    row_count: int | None = Field(None, ge=1, description="Overrides the request-level row_count for every screen under this feature")


class DimensionPick(BaseModel):
    """One setting of the profile: a dimension and the value picked for it. EVERY dimension is sent (Industry, Geography,
    Company Size, Language & Currency, Statutory Regime, ... and any dimension people created), not just two of them."""
    id:          str
    name:        str
    description: str = Field("", description="What the dimension means, so dimensions people created are understood too")
    priority:    int = Field(99, description="1 = highest. When two picks disagree about the data, the lower number wins")
    value_id:    str | None = None
    value:       str


class GenerateRequest(BaseModel):
    profile: ProfileMeta
    target_policy: Literal["fresh", "reuse_existing"] = Field(
        "fresh", description="fresh creates masters before children without initial ERP list queries; reuse_existing checks ERP first")
    replay_run_id: int | None = Field(
        None, ge=1, description="Replay a completed dependency-first run from this profile without generating new values")
    execution_mode: Literal["preview", "connected"] = Field(
        "preview", description="connected checks the selected ERP and saves in dependency order; requires X-Apm-Session")
    dimensions: list[DimensionPick] = Field(
        default_factory=list,
        description="All of the profile's dimension picks. They are read once, before any row is generated (see "
                    "Agents/dimension_brief_agent.py), and shape the data of every screen.",
    )
    domain:    str | None = Field(None, description="Resolved from the profile's Industry dimension selection, e.g. 'Manufacturing'")
    subdomain: str | None = Field(None, description="Optional further specialisation, if the frontend's dimensions ever add one")
    geography: str | None = Field(None, description="Resolved from the profile's Geography dimension selection, e.g. 'India'")
    features:  list[ResolvedFeature] = Field(..., min_length=1)
    row_count: int | None = Field(None, ge=1, description="Default rows per screen. Empty = Auto (the agent decides from the screen's combinations); a feature's own row_count overrides this")
    volume_mode: VolumeMode = Field("at_least", description="How row_count is read: at_least (a minimum, default), exact, or auto. Without a row_count it is always auto")
    auto_add_parents: bool = Field(
        True, description="When a selected screen has a foreign key to a screen that is not selected (and has no stored data), "
                           "generate that parent screen first and use its values. In connected mode, missing required ERP parents block when disabled."
    )


class ScreenResult(BaseModel):
    status:               str
    row_manifest: list[dict] = Field(default_factory=list, description="Portable row keys and parent references, aligned with rows")
    push_results: list[dict] = Field(default_factory=list, description="Per-row status and message; excludes raw ERP responses")
    target_database: str | None = None
    execution_mode: Literal["preview", "connected"] = "preview"
    message:               str | None = None
    feature_id:             str | None = None
    feature_name:           str | None = None
    data_template:          str | None = None
    resolved_via:           str | None = Field(
        None, description="How data_template was resolved to a module/screen: 'kms', 'manual_mapping', or None if unresolved"
    )
    fields_source:          str | None = Field(
        None, description="Where this screen's fields came from: 'kms' (KMS record's own field list, used as primary "
                           "when available) or 'architecture_agent' (parsed from the real component source)"
    )
    screen:                str
    module:                 str | None = Field(
        None, description="Module name to send back to /save-row (the APM-side module this screen resolved to)"
    )
    kms_module:             str | None = Field(None, description="The KMS module code this screen belongs to")
    screen_id:              str | None = Field(None, description="KMS screen id")
    resolved_path:          str | None = None
    fields:                 list[dict] = []
    rows:                   list[dict] = []
    row_count:              int = 0
    fields_total:           int | None = Field(
        None, description="How many fields the screen has in total (before any MAX_FIELDS_PER_SCREEN limit)"
    )
    fields_capped:          bool = Field(
        False, description="True when only the first MAX_FIELDS_PER_SCREEN fields were generated"
    )
    apm_ready:              bool = False
    apm_disabled_reason:    str | None = None
    resolved_geography:     str | None = Field(
        None, description="What the agent resolved the typed geography text to, e.g. 'Tamil Nadu, India'"
    )
    auto_added:             bool = Field(False, description="True when this screen was not selected: it was added because another screen needs it")
    auto_added_for:         list[str] = Field(default_factory=list, description="Screens that needed this auto-added screen")
    relationship_notes:     list[str] = Field(
        default_factory=list, description="Plain-language notes on how this screen used (or could not use) its parent screens' data"
    )
    option_notes:           list[str] = Field(
        default_factory=list, description="Plain-language notes on dropdown options: rows raised to cover every combination, per-field coverage (e.g. 'Nature 6/6'), anything not covered"
    )
    linked_entities:        list[dict] = Field(
        default_factory=list,
        description="The shared entities (employee, customer, branch ...) this screen's fields are linked to: [{type, label, role (master | linked | reference), fields, records}]",
    )
    consistency_notes:      list[str] = Field(
        default_factory=list, description="Values that were corrected so the same entity or code shows the same name as on the other screens"
    )
    reused:                 bool = Field(False, description="True when this screen was not generated: its rows were already in the profile database and were reused")
    reused_from_version:    int | None = Field(None, description="The version of this screen the reused rows came from")


class StorageScreen(BaseModel):
    """What a run did to one screen when it was stored."""
    screen:      str
    screen_key:  str | None = None
    screen_id:   str | None = None
    action:      Literal["new_version", "appended", "failed", "reused"]
    version_no:  int | None = Field(None, description="The screen's version this run created or added to (None when it failed)")
    rows_added:  int = 0
    total_rows:  int | None = Field(None, description="Rows in that version after this run")
    message:     str | None = None


class StorageInfo(BaseModel):
    """What happened when this run was stored in the profile's own database."""
    saved:        bool = False
    seq_no:       int | None = Field(None, description="The generation number of this run in the profile (#1, #2, ...)")
    version_no:   int | None = Field(None, description="Same as seq_no; kept for older clients (versions are per screen now)")
    run_id:       int | None = None
    status:       str | None = Field(None, description="completed | partial | failed | empty")
    mode:         str | None = None
    appended:     bool = Field(False, description="True when 'add rows' added rows to at least one existing screen version")
    rows_saved:   int = 0
    screens:      list[StorageScreen] = Field(default_factory=list, description="Per screen: new version / rows added / failed / reused")
    db_name:      str | None = None
    error:        str | None = None


class LogEntry(BaseModel):
    t:       float = Field(0, description="Seconds since the run started")
    level:   Literal["info", "warning", "error"] = "info"
    screen:  str | None = Field(None, description="The screen this line is about; None for run-wide lines")
    message: str


class GenerateResponse(BaseModel):
    profile_id: str
    results:    list[ScreenResult] = []
    storage:    StorageInfo | None = None
    logs:       list[LogEntry] = Field(default_factory=list, description="The readable log of this run, grouped by screen in the UI")


# ---------------------------------------------------------------------
# /generate runs as a background job: start it, then poll its progress
# ---------------------------------------------------------------------

class GenerateStartResponse(BaseModel):
    job_id: str


class JobScreen(BaseModel):
    """One screen of a run and where it stands."""
    key:        int
    screen:     str
    screen_id:  str | None = None
    feature_name: str | None = None
    status:     Literal["waiting", "generating", "done", "reused", "failed", "stopped"]
    row_count:  int = 0
    message:    str | None = Field(None, description="Why the screen failed (status 'failed')")
    auto_added: bool = False
    auto_added_for: list[str] = Field(default_factory=list)
    reused_from_version: int | None = None
    result_index: int | None = Field(None, description="Position of this screen's full result in the results list, once it has finished")
    seconds:    float | None = Field(None, description="How long this screen took to generate")
    started_at: float | None = Field(None, description="Seconds after the run began when this screen started generating")
    target_rows: int | None = Field(None, description="Rows this screen is generating")


class JobStatusResponse(BaseModel):
    job_id:     str
    profile_id: str
    status:     Literal["preparing", "running", "completed", "failed"]
    error:      str | None = None
    elapsed:    float = 0
    screens:    list[JobScreen] = []
    done:       int = Field(0, description="Screens finished so far (generated, reused or failed)")
    total:      int = Field(0, description="Screens in the run (0 while the run is still being prepared)")
    logs:       list[LogEntry] = Field(default_factory=list, description="Log lines from log_from on")
    log_next:   int = Field(0, description="Pass this as log_from on the next poll")
    results:    list[ScreenResult] = Field(default_factory=list, description="Finished screens (with rows) from result_from on")
    result_next: int = Field(0, description="Pass this as result_from on the next poll")
    storage:    StorageInfo | None = None
    profile_name: str | None = None
    mode:       str | None = None
    cancel_requested: bool = Field(False, description="A stop was requested; the run ends after the screen being generated")
    tokens:     dict | None = Field(None, description="LLM tokens used so far by this run: total, per step and per screen (as reported by OpenAI)")


class ActiveJobResponse(BaseModel):
    job_id:     str | None = Field(None, description="The run still in progress, or null when none is")
    profile_id: str | None = None
    profile_name: str | None = None
    mode:       str | None = None


class SaveRowRequest(BaseModel):
    module: str = Field(..., description="Module name as submitted to /generate")
    screen: str = Field(..., description="Screen name whose row this is")
    row:    dict[str, Any] = Field(..., description="A single generated/edited preview row")
    profile_id: str | None = Field(None, description="The profile the row belongs to (used to remember pushed unique keys)")
    screen_id:  str | None = Field(None, description="The screen's KMS id (used to remember pushed unique keys)")
    row_id:     int | None = Field(None, description="Id of the stored row (dd_rows.id) when pushed from the profile data page; "
                                                     "the push result is saved on that row. Without it the stored row is found by its values.")


class SaveRowResponse(BaseModel):
    ok:          bool
    status_code: int | None = None
    error:       str | None = None
    detail:      str | None = Field(
        None, description="APM's own explanation of a failure (ErrorBody / ErrorInnerException), verbatim."
    )
    url:         str | None = Field(None, description="The exact URL the row was posted to (shows which APM host was used).")
    filled_from_login: list[str] = Field(
        default_factory=list,
        description="System/audit fields (CreatedById, TenantId, ...) filled from the Login header.",
    )
    login_warnings: list[str] = Field(default_factory=list, description="Problems spotted in the Login header.")
    pushed_values: dict[str, Any] = Field(
        default_factory=dict,
        description="Text values APM holds that differ from the row as shown (a code made unique, a value cut to its column "
                    "width). The stored row is updated to them, so the screen shows exactly what was pushed.",
    )
    response:    Any = None
    missing_required_fields: list[str] = Field(
        default_factory=list,
        description="APM-required fields (per swagger.json 'required') that were "
                     "absent or empty in this row. Save is still attempted -- this "
                     "is a warning, not a hard block -- but APM itself is likely "
                     "to reject the save if this list is non-empty.",
    )
    unmatched_apm_fields: list[str] = Field(
        default_factory=list,
        description="APM schema fields that had no exact or fuzzy-matched "
                     "counterpart anywhere in the submitted row, so nothing was "
                     "sent for them.",
    )
    unmatched_frontend_fields: list[str] = Field(
        default_factory=list,
        description="Keys present in the submitted row that didn't match any "
                     "APM schema field (exactly or fuzzily), so they were dropped "
                     "from the save body.",
    )
    adjusted_fields: list[str] = Field(
        default_factory=list,
        description="Values that were shortened to fit a known size limit before the row was sent to APM "
                     "(e.g. \"UOMGstUOMCode: 'GST-2' -> 'GS2' (allowed 3 characters)\"). Nothing is changed silently.",
    )

# ---------------------------------------------------------------------
# /plan -- what Generate will do about related screens, before anything is generated
# ---------------------------------------------------------------------

class PlanRequest(BaseModel):
    profile_id: str | None = Field(None, description="Used to find parent data already stored in the profile (the current version of each screen)")
    features: list[ResolvedFeature] = Field(..., min_length=1)
    auto_add_parents: bool = True


class PlanNotice(BaseModel):
    level:   Literal["info", "warning"]
    kind:    str = Field(..., description="auto_added | in_run | reused | not_generated | unavailable | limit")
    screen:  str | None = Field(None, description="KMS id of the parent screen the notice is about")
    parent:  str | None = Field(None, description="Display name of that parent screen")
    message: str


class PlannedScreen(BaseModel):
    screen_id: str
    name:      str
    auto_added: bool = False
    rows:      int | None = Field(None, description="For a reused screen: how many rows are already stored")
    version:   int | None = Field(None, description="For a reused screen: the version of that screen the rows are in")


class PlanResponse(BaseModel):
    notices:  list[PlanNotice] = []
    order:    list[PlannedScreen] = Field(default_factory=list, description="Every screen of the run, parents first")
    auto_added: list[PlannedScreen] = []
    reused:   list[PlannedScreen] = Field(default_factory=list, description="Related screens whose data is already in the profile database and will be reused")
    unresolved: list[str] = Field(default_factory=list, description="Requested screens KMS does not know (they cannot be planned)")

# ---------------------------------------------------------------------
# GetPlanPreview -- what Generate will do to EACH screen (new version / add rows), before anything is generated
# ---------------------------------------------------------------------

class PlanPreviewRequest(BaseModel):
    profile_id: str = Field(..., description="The profile whose stored data is looked at")
    mode: GenerationMode = Field("partial", description="full | partial (new version of each screen) or add (add rows to each screen's current version)")
    features: list[ResolvedFeature] = Field(..., min_length=1)
    row_count: int | None = Field(None, ge=1, description="Default rows per screen (Auto when empty); a feature's own row_count overrides it")
    volume_mode: VolumeMode = Field("at_least", description="How row_count is read: at_least (a minimum, default), exact, or auto")
    auto_add_parents: bool = True
    dimensions: list[DimensionPick] = Field(default_factory=list, description="The profile's dimension picks, to show what they change on each screen")
    geography: str | None = None


class PlanPreviewScreen(BaseModel):
    screen_id:       str
    name:            str
    auto_added:      bool = Field(False, description="Not selected, but generated first because a selected screen needs it")
    action:          Literal["new_version", "add_rows", "first_version", "reuse"]
    current_version: int | None = Field(None, description="The screen's current version now (None = no data yet)")
    current_rows:    int = 0
    target_version:  int | None = Field(None, description="The version that will be created, or added to (None for a reused screen)")
    rows_to_add:     int = 0
    rows_after:      int = 0
    rows_reason:     str = Field("", description="Why this many rows, e.g. 'You asked for 5; generating 12 so every combination appears (Status (3) x Type (4) = 12).'")
    rows_requested:  int | None = Field(None, description="The number the user asked for (None = Auto)")
    rows_estimated:  bool = Field(True, description="The row number is an estimate from the screen's feature catalog; the generator counts again with the real fields")
    dimension_effects: list[str] = Field(default_factory=list, description="What the profile's dimensions change on this screen, e.g. 'Currency: all 8 currency options are used.'")
    text:            str = Field(..., description="One plain sentence, e.g. 'Customer: currently v2, 120 rows \u2192 will create v3'")


class PlanPreviewResponse(BaseModel):
    mode:        str
    screens:     list[PlanPreviewScreen] = Field(default_factory=list, description="Every screen of the run, parents first, then what will happen to it")
    notices:     list[PlanNotice] = Field(default_factory=list, description="Same notices as /plan (related screens)")
    unresolved:  list[str] = Field(default_factory=list, description="Requested screens KMS does not know (they cannot be generated)")

class VerifyRowInput(BaseModel):
    row_id: int | None = Field(None, description="Id of the stored row (profile data page); None for a Generator row")
    data: dict[str, Any] = Field(..., description="The row as it is now, with every edit")
    edited: bool = Field(False, description="The row was changed or added by a person after it was generated")
    pushed: bool = Field(False, description="The row is already saved in APM")


class VerifyRowsRequest(BaseModel):
    profile_id: str | None = Field(None, description="Used to read the parent screens' stored values and the profile's connected universe")
    module: str | None = None
    screen: str
    screen_id: str | None = None
    fields: list[dict] = Field(default_factory=list, description="The screen's field records as returned with the rows; read from KMS when empty or incomplete")
    rows: list[VerifyRowInput] = Field(..., min_length=1, max_length=20000)
    domain: str | None = None
    geography: str | None = None
    use_agent: bool = Field(True, description="Also let the verifying agent judge meaning and plausibility and propose fixes the rules cannot")


class VerifyIssue(BaseModel):
    field: str | None = None
    severity: Literal["error", "warning"]
    code: str
    message: str
    suggestion: Any = Field(None, description="The value this cell should have; applying it fixes the issue")
    source: str = Field("rules", description="rules | universe | agent | rules+agent")


class VerifyRowResult(BaseModel):
    index: int
    row_id: int | None = None
    status: Literal["ok", "warn", "block"]
    issues: list[VerifyIssue] = Field(default_factory=list)


class VerifyRowsResponse(BaseModel):
    ok: int = 0
    warn: int = 0
    block: int = 0
    can_push: bool = Field(True, description="False while any row has an error")
    rows: list[VerifyRowResult] = Field(default_factory=list)
    agent_used: bool = False
    notes: list[str] = Field(default_factory=list)
