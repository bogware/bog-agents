"""`HarnessProfile.middleware_prompt_overrides` and the `write_todos` description override."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from langchain.agents.middleware.todo import WRITE_TODOS_SYSTEM_PROMPT, WRITE_TODOS_TOOL_DESCRIPTION
from langchain_core.messages import HumanMessage

from bog_agents.feature_config import FeatureConfig
from bog_agents.graph import create_agent
from bog_agents.middleware.subagents import TASK_SYSTEM_PROMPT
from bog_agents.profiles.harness import harness_profiles as hp
from bog_agents.profiles.harness.harness_profiles import (
    PROMPT_OVERRIDE_MIDDLEWARE,
    HarnessProfile,
    HarnessProfileConfig,
    _merge_profiles,
    register_harness_profile,
)
from bog_agents.token_audit import RecordingChatModel

if TYPE_CHECKING:
    from collections.abc import Iterator

TODO_PROMPT = "## todos\n\nTrack multi-step work with `write_todos`."
TASK_PROMPT = "## delegation\n\nHand independent work to a subagent with `task`."
TODO_DESCRIPTION = "Replace the task list."


@pytest.fixture
def profile_key() -> Iterator[str]:
    """A registry key that is removed again after the test."""
    key = "prompt-override-test"
    try:
        yield key
    finally:
        hp._HARNESS_PROFILES.pop(key, None)


def _first_request(profile_key: str | None) -> tuple[str, dict[str, str]]:
    """Run one turn and return the system prompt and tool descriptions the model was sent."""
    model = RecordingChatModel()
    agent = create_agent(model=model, config=FeatureConfig(harness_profile=profile_key))
    agent.invoke({"messages": [HumanMessage("hi")]})
    call = model.calls[0]
    system = call["messages"][0]
    content = system.content
    text = content if isinstance(content, str) else "".join(block.get("text", "") for block in content if isinstance(block, dict))
    return text, {_name(tool): _description(tool) for tool in call["tools"]}


def _name(tool: Any) -> str:
    return tool["name"] if isinstance(tool, dict) else tool.name


def _description(tool: Any) -> str:
    return tool["description"] if isinstance(tool, dict) else tool.description


class TestTheField:
    @pytest.mark.parametrize("cls", [HarnessProfile, HarnessProfileConfig])
    def test_the_mapping_is_copied_and_frozen(self, cls: type) -> None:
        source = {"TodoListMiddleware": TODO_PROMPT}
        profile = cls(middleware_prompt_overrides=source)
        source["TodoListMiddleware"] = "changed afterwards"

        assert profile.middleware_prompt_overrides["TodoListMiddleware"] == TODO_PROMPT
        with pytest.raises(TypeError):
            profile.middleware_prompt_overrides["TodoListMiddleware"] = "x"

    @pytest.mark.parametrize("cls", [HarnessProfile, HarnessProfileConfig])
    def test_a_name_with_no_hook_is_refused(self, cls: type) -> None:
        with pytest.raises(ValueError, match="TodoListMidleware"):
            cls(middleware_prompt_overrides={"TodoListMidleware": TODO_PROMPT})

    def test_the_supported_names_are_the_two_with_a_hook(self) -> None:
        assert frozenset({"TodoListMiddleware", "SubAgentMiddleware"}) == PROMPT_OVERRIDE_MIDDLEWARE

    def test_the_default_is_empty(self) -> None:
        assert dict(HarnessProfile().middleware_prompt_overrides) == {}
        assert "middleware_prompt_overrides" not in HarnessProfileConfig().to_dict()

    def test_a_merge_keeps_both_sides_and_the_override_wins(self) -> None:
        base = HarnessProfile(middleware_prompt_overrides={"TodoListMiddleware": "base todo", "SubAgentMiddleware": "base task"})
        override = HarnessProfile(middleware_prompt_overrides={"SubAgentMiddleware": TASK_PROMPT})

        merged = _merge_profiles(base, override)

        assert dict(merged.middleware_prompt_overrides) == {"TodoListMiddleware": "base todo", "SubAgentMiddleware": TASK_PROMPT}

    def test_it_survives_the_declarative_round_trip(self) -> None:
        config = HarnessProfileConfig(middleware_prompt_overrides={"TodoListMiddleware": TODO_PROMPT})

        as_dict = config.to_dict()
        again = HarnessProfileConfig.from_dict(as_dict)

        assert as_dict == {"middleware_prompt_overrides": {"TodoListMiddleware": TODO_PROMPT}}
        assert dict(again.middleware_prompt_overrides) == {"TodoListMiddleware": TODO_PROMPT}
        assert dict(again.to_harness_profile().middleware_prompt_overrides) == {"TodoListMiddleware": TODO_PROMPT}
        assert dict(HarnessProfileConfig.from_harness_profile(again.to_harness_profile()).middleware_prompt_overrides) == {
            "TodoListMiddleware": TODO_PROMPT
        }

    def test_a_non_string_value_is_refused_when_loading(self) -> None:
        with pytest.raises(TypeError, match="middleware_prompt_overrides"):
            HarnessProfileConfig.from_dict({"middleware_prompt_overrides": {"TodoListMiddleware": 3}})


class TestAssembly:
    def test_without_a_profile_the_stock_sections_are_sent(self) -> None:
        prompt, tools = _first_request(None)

        assert WRITE_TODOS_SYSTEM_PROMPT in prompt
        assert TASK_SYSTEM_PROMPT in prompt
        assert tools["write_todos"] == WRITE_TODOS_TOOL_DESCRIPTION

    def test_the_todo_section_is_replaced(self, profile_key: str) -> None:
        register_harness_profile(profile_key, HarnessProfile(middleware_prompt_overrides={"TodoListMiddleware": TODO_PROMPT}))

        prompt, tools = _first_request(profile_key)

        assert TODO_PROMPT in prompt
        assert WRITE_TODOS_SYSTEM_PROMPT not in prompt
        assert TASK_SYSTEM_PROMPT in prompt
        assert tools["write_todos"] == WRITE_TODOS_TOOL_DESCRIPTION

    def test_the_task_section_is_replaced(self, profile_key: str) -> None:
        register_harness_profile(profile_key, HarnessProfile(middleware_prompt_overrides={"SubAgentMiddleware": TASK_PROMPT}))

        prompt, _tools = _first_request(profile_key)

        assert TASK_PROMPT in prompt
        assert TASK_SYSTEM_PROMPT not in prompt
        assert WRITE_TODOS_SYSTEM_PROMPT in prompt

    def test_the_write_todos_description_is_replaced(self, profile_key: str) -> None:
        register_harness_profile(profile_key, HarnessProfile(tool_description_overrides={"write_todos": TODO_DESCRIPTION}))

        prompt, tools = _first_request(profile_key)

        assert tools["write_todos"] == TODO_DESCRIPTION
        assert WRITE_TODOS_SYSTEM_PROMPT in prompt
