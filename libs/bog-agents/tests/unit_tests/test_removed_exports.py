"""Names removed in 0.10.0 are gone from the export tables and say why when asked for."""

from __future__ import annotations

import importlib

import pytest

import bog_agents
import bog_agents.middleware
from bog_agents._removed import REMOVED_IN_0_10, missing_attribute_message

_REMOVED_MODULES = (
    "bog_agents.builder",
    "bog_agents.middleware.agent_replay",
    "bog_agents.middleware.background_jobs",
    "bog_agents.middleware.hot_reload_skills",
    "bog_agents.middleware.model_cascade",
    "bog_agents.middleware.offline_mode",
    "bog_agents.middleware.scheduled_runs",
    "bog_agents.middleware.self_improving",
    "bog_agents.middleware.smart_approvals",
)


@pytest.mark.parametrize("name", sorted(REMOVED_IN_0_10))
def test_a_removed_name_is_no_longer_exported(name: str) -> None:
    assert name not in bog_agents.__all__
    assert name not in bog_agents.middleware.__all__
    assert not hasattr(bog_agents, name)
    assert not hasattr(bog_agents.middleware, name)


@pytest.mark.parametrize("module", _REMOVED_MODULES)
def test_a_removed_module_cannot_be_imported(module: str) -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_asking_for_the_builder_points_at_create_agent() -> None:
    with pytest.raises(AttributeError, match=r"removed from bog_agents in bog-agents 0\.10\.0.*create_agent"):
        _ = bog_agents.AgentBuilder  # ty: ignore[unresolved-attribute]


def test_asking_the_middleware_package_for_a_removed_class_says_it_was_removed() -> None:
    with pytest.raises(AttributeError, match=r"'SmartApprovalsMiddleware' was removed from bog_agents\.middleware"):
        _ = bog_agents.middleware.SmartApprovalsMiddleware  # ty: ignore[unresolved-attribute]


def test_importing_a_removed_name_fails_as_an_import_error() -> None:
    with pytest.raises(ImportError):
        from bog_agents import AgentBuilder  # noqa: F401  # ty: ignore[unresolved-import]


def test_a_name_that_never_existed_keeps_the_plain_message() -> None:
    assert missing_attribute_message("bog_agents", "NoSuchThing") == "module 'bog_agents' has no attribute 'NoSuchThing'"
    with pytest.raises(AttributeError, match="has no attribute 'NoSuchThing'"):
        _ = bog_agents.NoSuchThing  # ty: ignore[unresolved-attribute]


def test_every_remaining_export_still_resolves() -> None:
    """Nothing left in the export tables points at a deleted module."""
    for name in bog_agents.middleware.__all__:
        assert getattr(bog_agents.middleware, name) is not None, name
