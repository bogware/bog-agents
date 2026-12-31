"""Names that used to be exported and what to use instead.

Looked up only when an attribute is missing, so a caller who still names one
gets the reason in the `AttributeError` instead of a bare "no attribute".
"""

from __future__ import annotations

_NEVER_ATTACHED = "`create_agent` never attached it and it has no replacement"
_USE_CREATE_AGENT = "build the agent with `create_agent(config=FeatureConfig(...))`"

REMOVED_IN_0_10: dict[str, str] = {
    "AgentBuilder": _USE_CREATE_AGENT,
    "AgentConfig": _USE_CREATE_AGENT,
    "AgentReplayMiddleware": _NEVER_ATTACHED,
    "BackgroundJobsMiddleware": _NEVER_ATTACHED,
    "HotReloadSkillsMiddleware": _NEVER_ATTACHED,
    "JobRecord": _NEVER_ATTACHED,
    "ModelCascadeMiddleware": _NEVER_ATTACHED,
    "OfflineModeMiddleware": _NEVER_ATTACHED,
    "ScheduledRunsMiddleware": "schedule runs with the `bog-agents-daemon` package",
    "SelfImprovingMiddleware": _NEVER_ATTACHED,
    "SmartApprovalsMiddleware": _NEVER_ATTACHED,
    "load_all_jobs": _NEVER_ATTACHED,
    "load_job": _NEVER_ATTACHED,
    "make_job_id": _NEVER_ATTACHED,
    "save_job": _NEVER_ATTACHED,
}
"""Exports removed in bog-agents 0.10.0, each with a one-line pointer."""


def missing_attribute_message(module: str, name: str) -> str:
    """Return the `AttributeError` text for a name `module` does not export.

    Args:
        module: The module the name was looked up on.
        name: The missing attribute.

    Returns:
        The usual "no attribute" text, or the removal notice for a name that
        was exported before 0.10.0.
    """
    hint = REMOVED_IN_0_10.get(name)
    if hint is None:
        return f"module {module!r} has no attribute {name!r}"
    return f"{name!r} was removed from {module} in bog-agents 0.10.0: {hint}"
