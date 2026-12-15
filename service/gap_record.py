"""One shape for every "PIE is missing / disagrees" finding, shared by the frontend-source merge, the parent resolver and
(later) the PIE gaps report. Findings found while resolving screens are kept in memory per screen so a report can read them."""

ISSUES = (
    "NO_FIELDS", "NO_TABLE_MAPPING", "LINK_WITHOUT_PARENT", "NO_DEPENDENCIES", "NO_MAX_LENGTH", "NO_REQUIRED_FLAGS",
    "IN_FRONTEND_NOT_IN_PIE", "FILLED_FROM_FE", "CONFLICT_PIE_FE", "CONFLICT_PIE_INFERRED", "INFERRED_PARENT",
    "NO_SAVE_ENDPOINT", "VIEW_ONLY", "ACTION_ONLY", "ENDPOINT_UNVERIFIED", "EXTERNAL_MISSING_IN_TARGET",
    "NO_OPTIONS_FOR_ENUM",
)


def make(module, screen_id, screen_name, issue, detail, *, field=None, severity="warning", source="pie",
         suggested_fix="", owner_module=None):
    if issue not in ISSUES:
        raise ValueError(f"Unknown gap issue {issue}")
    return {"module": module, "screen_id": screen_id, "screen_name": screen_name, "field": field, "issue": issue,
            "detail": detail, "severity": severity, "source": source, "suggested_fix": suggested_fix,
            "owner_module": owner_module or module}


_by_screen: dict[tuple[str, str], dict[str, list[dict]]] = {}


def remember(screen_id, origin, gaps):
    """Replace what `origin` (fe_merge | parents) found for this screen."""
    _by_screen.setdefault(str(screen_id).upper(), {})[origin] = list(gaps)


def recorded(screen_id=None):
    if screen_id is not None:
        return [g for lst in _by_screen.get(str(screen_id).upper(), {}).values() for g in lst]
    return [g for per in _by_screen.values() for lst in per.values() for g in lst]