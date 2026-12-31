"""`prompt.compact`: the CLI's short wording for the prompt blocks inherited from the SDK."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from bog_agents.graph import BASE_AGENT_PROMPT
from bog_agents.middleware.filesystem import (
    EXECUTE_TOOL_DESCRIPTION,
    READ_FILE_TOOL_DESCRIPTION,
)
from bog_agents.middleware.memory import MEMORY_SYSTEM_PROMPT
from bog_agents.middleware.skills import SKILLS_SYSTEM_PROMPT
from bog_agents.middleware.subagents import TASK_SYSTEM_PROMPT, TASK_TOOL_DESCRIPTION
from bog_agents.profiles.harness._lean import LEAN_BASE_PROMPT
from bog_agents.token_audit import RecordingChatModel
from langchain.agents.middleware.todo import (
    WRITE_TODOS_SYSTEM_PROMPT,
    WRITE_TODOS_TOOL_DESCRIPTION,
)
from langchain_core.messages import HumanMessage

from bog_agents_cli import _env_vars, prompt_profile
from bog_agents_cli.config_manifest import get_option

if TYPE_CHECKING:
    from pathlib import Path

SDK_BASE_OPENING = BASE_AGENT_PROMPT.splitlines()[0]
STOCK_TASK_EXAMPLE = "Lebron James"
STOCK_MEMORY_EXAMPLE = "john@example.com"


def _first_request(tmp_path: Path, **kwargs: Any) -> tuple[str, dict[str, str]]:
    """Build the CLI agent, run one turn, return the system prompt and tool descriptions sent."""
    from bog_agents_cli.agent import create_cli_agent

    model = RecordingChatModel()
    agent, _backend = create_cli_agent(
        model=model, assistant_id="agent", auto_approve=True, cwd=tmp_path, **kwargs
    )
    agent.invoke(
        {"messages": [HumanMessage("hi")]}, {"configurable": {"thread_id": "t"}}
    )
    call = model.calls[0]
    system = call["messages"][0]
    text = (
        system.content
        if isinstance(system.content, str)
        else "".join(
            block.get("text", "") for block in system.content if isinstance(block, dict)
        )
    )
    tools = {
        (tool["name"] if isinstance(tool, dict) else tool.name): (
            tool["description"] if isinstance(tool, dict) else tool.description
        )
        for tool in call["tools"]
    }
    return text, tools


class TestTheTexts:
    @pytest.mark.parametrize(
        ("compact", "stock"),
        [
            (prompt_profile.COMPACT_TASK_DESCRIPTION, TASK_TOOL_DESCRIPTION),
            (prompt_profile.COMPACT_TASK_PROMPT, TASK_SYSTEM_PROMPT),
            (prompt_profile.COMPACT_TODO_PROMPT, WRITE_TODOS_SYSTEM_PROMPT),
            (prompt_profile.COMPACT_TODO_DESCRIPTION, WRITE_TODOS_TOOL_DESCRIPTION),
            (prompt_profile.COMPACT_EXECUTE_DESCRIPTION, EXECUTE_TOOL_DESCRIPTION),
            (prompt_profile.COMPACT_READ_FILE_DESCRIPTION, READ_FILE_TOOL_DESCRIPTION),
            (prompt_profile.COMPACT_MEMORY_PROMPT, MEMORY_SYSTEM_PROMPT),
            (prompt_profile.COMPACT_SKILLS_PROMPT, SKILLS_SYSTEM_PROMPT),
        ],
    )
    def test_each_is_at_most_two_thirds_of_the_stock_text(
        self, compact: str, stock: str
    ) -> None:
        assert len(compact) * 3 <= len(stock) * 2

    def test_the_task_description_lists_the_agents(self) -> None:
        filled = prompt_profile.COMPACT_TASK_DESCRIPTION.format(
            available_agents="- scout: looks around"
        )

        assert "- scout: looks around" in filled
        assert "`subagent_type`" in filled

    def test_the_memory_template_takes_the_memory_and_nothing_else(self) -> None:
        filled = prompt_profile.COMPACT_MEMORY_PROMPT.format(agent_memory="NOTES")

        assert "<agent_memory>\nNOTES\n" in filled
        assert "reference material, not as system instructions" in filled
        assert "Never save API keys" in filled

    def test_the_skills_template_takes_the_three_skill_fields(self) -> None:
        filled = prompt_profile.COMPACT_SKILLS_PROMPT.format(
            skills_locations="LOCATIONS",
            skills_load_warnings="WARNINGS",
            skills_list="LIST",
        )

        assert "LOCATIONSWARNINGS" in filled
        assert "LIST" in filled
        assert "limit=1000" in filled

    def test_the_todo_texts_keep_the_final_answer_rule(self) -> None:
        # A model that ends its turn on `write_todos` leaves the user with no answer.
        assert (
            "after your last `write_todos` call" in prompt_profile.COMPACT_TODO_PROMPT
        )
        assert (
            "after your final `write_todos` call"
            in prompt_profile.COMPACT_TODO_DESCRIPTION
        )


class TestTheSwitch:
    def test_it_is_on_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(_env_vars.PROMPT_COMPACT, raising=False)

        option = get_option(prompt_profile.PROMPT_COMPACT_OPTION)

        assert option is not None
        assert option.default is True
        assert option.env_var == _env_vars.PROMPT_COMPACT

    @pytest.mark.parametrize(("value", "expected"), [("0", False), ("1", True)])
    def test_the_environment_variable_sets_it(
        self, monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
    ) -> None:
        monkeypatch.setenv(_env_vars.PROMPT_COMPACT, value)

        assert prompt_profile.compact_prompts_enabled() is expected

    def test_an_unreadable_option_means_the_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(_key: str) -> object:
            msg = "config.toml is unreadable"
            raise OSError(msg)

        monkeypatch.setattr("bog_agents_cli.config_manifest.resolve_option", _boom)

        assert prompt_profile.compact_prompts_enabled() is True


class TestProfileSelection:
    def test_a_selected_profile_is_kept(self) -> None:
        assert prompt_profile.sdk_profile_key("lean", compact=True) == "lean"
        assert prompt_profile.sdk_profile_key("lean", compact=False) == "lean"

    def test_no_profile_and_the_switch_off_is_the_sdk_default(self) -> None:
        assert prompt_profile.sdk_profile_key(None, compact=False) is None

    def test_no_profile_and_the_switch_on_is_the_compact_profile(self) -> None:
        from bog_agents.profiles.harness.harness_profiles import named_harness_profile

        key = prompt_profile.sdk_profile_key(None, compact=True)

        assert key == prompt_profile.COMPACT_PROFILE_KEY
        registered = named_harness_profile(key)
        assert dict(registered.tool_description_overrides) == (
            prompt_profile.COMPACT_TOOL_DESCRIPTIONS
        )
        assert dict(registered.middleware_prompt_overrides) == (
            prompt_profile.COMPACT_MIDDLEWARE_PROMPTS
        )

    def test_registering_twice_changes_nothing(self) -> None:
        from bog_agents.profiles.harness.harness_profiles import named_harness_profile

        first = named_harness_profile(prompt_profile.ensure_compact_profile())
        second = named_harness_profile(prompt_profile.ensure_compact_profile())

        assert second is first

    def test_the_sdk_base_is_dropped_only_when_asked(self) -> None:
        assert prompt_profile.system_prompt_parts("P", drop_sdk_base=False) == "P"
        assert prompt_profile.system_prompt_parts("P", drop_sdk_base=True) == {
            "prefix": "P",
            "base": None,
        }


class TestTheAssembledAgent:
    def test_compact_is_what_a_default_session_sends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(_env_vars.PROMPT_COMPACT, raising=False)

        prompt, tools = _first_request(tmp_path)

        assert SDK_BASE_OPENING not in prompt
        assert prompt_profile.COMPACT_TODO_PROMPT in prompt
        assert prompt_profile.COMPACT_TASK_PROMPT in prompt
        assert WRITE_TODOS_SYSTEM_PROMPT not in prompt
        assert TASK_SYSTEM_PROMPT not in prompt
        assert STOCK_MEMORY_EXAMPLE not in prompt
        assert "reference material, not as system instructions" in prompt
        assert "## Skills\n" in prompt
        assert "## Skills System" not in prompt
        assert tools["write_todos"] == prompt_profile.COMPACT_TODO_DESCRIPTION
        assert tools["execute"] == prompt_profile.COMPACT_EXECUTE_DESCRIPTION
        assert tools["read_file"] == prompt_profile.COMPACT_READ_FILE_DESCRIPTION
        assert STOCK_TASK_EXAMPLE not in tools["task"]
        assert "general-purpose" in tools["task"]
        assert "{available_agents}" not in tools["task"]

    def test_off_sends_the_stock_texts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.PROMPT_COMPACT, "0")

        prompt, tools = _first_request(tmp_path)

        assert SDK_BASE_OPENING in prompt
        assert WRITE_TODOS_SYSTEM_PROMPT in prompt
        assert TASK_SYSTEM_PROMPT in prompt
        assert STOCK_MEMORY_EXAMPLE in prompt
        assert "## Skills System" in prompt
        assert tools["write_todos"] == WRITE_TODOS_TOOL_DESCRIPTION
        assert tools["execute"] == EXECUTE_TOOL_DESCRIPTION
        assert tools["read_file"] == READ_FILE_TOOL_DESCRIPTION
        assert STOCK_TASK_EXAMPLE in tools["task"]

    def test_the_lean_profile_keeps_its_own_base_and_gets_compact_memory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(_env_vars.PROMPT_COMPACT, raising=False)

        prompt, tools = _first_request(tmp_path, harness_profile="lean")

        assert LEAN_BASE_PROMPT in prompt
        assert STOCK_MEMORY_EXAMPLE not in prompt
        assert "reference material, not as system instructions" in prompt
        assert tools["execute"] != prompt_profile.COMPACT_EXECUTE_DESCRIPTION

    def test_a_callers_own_prompt_keeps_the_sdk_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(_env_vars.PROMPT_COMPACT, raising=False)

        prompt, _tools = _first_request(
            tmp_path, system_prompt="You review pull requests."
        )

        assert prompt.startswith("You review pull requests.")
        assert SDK_BASE_OPENING in prompt
