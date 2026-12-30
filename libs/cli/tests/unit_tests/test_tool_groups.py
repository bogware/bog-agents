"""Opt-in tool groups: parsing, middleware assembly, persistence, `/tools` and the agent default."""

from __future__ import annotations

import tomllib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from bog_agents_cli import _env_vars, model_config, tool_groups
from bog_agents_cli.tool_groups import (
    GROUP_NAMES,
    TOOL_GROUPS,
    build_group_middleware,
    enabled_groups,
    group_tool_stats,
    parse_groups,
    run_tools_command,
    save_tool_groups,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated `config.toml`, with no env override in effect."""
    path = tmp_path / "config.toml"
    monkeypatch.setattr(model_config, "DEFAULT_CONFIG_PATH", path)
    monkeypatch.delenv(_env_vars.TOOL_GROUPS, raising=False)
    return path


def _tool_names(middleware: list[Any]) -> set[str]:
    return {
        tool.name for mw in middleware for tool in (getattr(mw, "tools", None) or ())
    }


class TestParseGroups:
    def test_nothing_configured_enables_nothing(self) -> None:
        assert parse_groups(None) == (frozenset(), ())
        assert parse_groups("") == (frozenset(), ())
        assert parse_groups("none") == (frozenset(), ())

    def test_commas_and_spaces_both_separate(self) -> None:
        assert parse_groups("browser, pr testing")[0] == {"browser", "pr", "testing"}

    def test_names_are_case_insensitive(self) -> None:
        assert parse_groups("Browser,PR")[0] == {"browser", "pr"}

    def test_all_enables_every_group(self) -> None:
        assert parse_groups("all")[0] == set(GROUP_NAMES)

    def test_a_list_is_accepted(self) -> None:
        assert parse_groups(["browser", "pr"])[0] == {"browser", "pr"}

    def test_unknown_names_are_reported_once_and_do_not_block_known_ones(self) -> None:
        enabled, unknown = parse_groups("browser,bogus,bogus,pr")

        assert enabled == {"browser", "pr"}
        assert unknown == ("bogus",)


class TestCatalogue:
    def test_group_names_are_unique(self) -> None:
        assert len(set(GROUP_NAMES)) == len(GROUP_NAMES)

    @pytest.mark.parametrize("group", TOOL_GROUPS, ids=lambda group: group.name)
    def test_every_group_loads_and_delivers_tools(
        self, group: tool_groups.ToolGroup
    ) -> None:
        count, tokens = group_tool_stats(group)

        assert count > 0
        assert tokens > 0


class TestBuildGroupMiddleware:
    def test_no_groups_builds_nothing(self, tmp_path: Path) -> None:
        assert build_group_middleware((), working_dir=tmp_path) == []

    def test_all_groups_build_in_the_canonical_order(self, tmp_path: Path) -> None:
        built = build_group_middleware(GROUP_NAMES, working_dir=tmp_path)

        assert [type(mw).__name__ for mw in built] == [
            group.class_name for group in TOOL_GROUPS
        ]

    def test_only_the_requested_group_is_built(self, tmp_path: Path) -> None:
        built = build_group_middleware({"browser"}, working_dir=tmp_path)

        assert [type(mw).__name__ for mw in built] == ["BrowserAgentMiddleware"]

    def test_host_only_groups_are_skipped_for_a_remote_sandbox(
        self, tmp_path: Path
    ) -> None:
        built = build_group_middleware(
            GROUP_NAMES, working_dir=tmp_path, remote_sandbox=True
        )
        names = {type(mw).__name__ for mw in built}

        assert "WorktreeMiddleware" not in names
        assert "PRManagementMiddleware" not in names
        assert "BrowserAgentMiddleware" in names

    def test_worktree_group_needs_git_tools(self, tmp_path: Path) -> None:
        built = build_group_middleware(
            GROUP_NAMES, working_dir=tmp_path, git_tools=False
        )

        assert "WorktreeMiddleware" not in {type(mw).__name__ for mw in built}

    def test_a_group_that_cannot_be_imported_is_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broken = tool_groups.ToolGroup(
            "broken", "x", "bog_agents.middleware.does_not_exist", "Nope"
        )
        monkeypatch.setattr(tool_groups, "TOOL_GROUPS", (broken, *TOOL_GROUPS))

        built = build_group_middleware({"broken", "browser"}, working_dir=tmp_path)

        assert [type(mw).__name__ for mw in built] == ["BrowserAgentMiddleware"]


class TestPersistence:
    def test_round_trip_through_config_toml(self, config_path: Path) -> None:
        assert save_tool_groups({"pr", "browser"}) is True

        assert (
            tomllib.loads(config_path.read_text(encoding="utf-8"))["tools"]["groups"]
            == "browser,pr"
        )
        assert enabled_groups() == {"browser", "pr"}

    def test_other_settings_are_preserved(self, config_path: Path) -> None:
        config_path.write_text(
            '[models]\ndefault = "ollama:qwen3"\n\n[tools]\nadvisor = true\n',
            encoding="utf-8",
        )

        save_tool_groups({"browser"})

        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        assert data["models"]["default"] == "ollama:qwen3"
        assert data["tools"] == {"advisor": True, "groups": "browser"}

    def test_every_group_is_stored_as_all(self, config_path: Path) -> None:
        save_tool_groups(GROUP_NAMES)

        assert (
            tomllib.loads(config_path.read_text(encoding="utf-8"))["tools"]["groups"]
            == "all"
        )

    def test_no_groups_removes_the_key(self, config_path: Path) -> None:
        save_tool_groups({"browser"})
        save_tool_groups(())

        assert "tools" not in tomllib.loads(config_path.read_text(encoding="utf-8"))
        assert enabled_groups() == frozenset()

    def test_an_unparseable_config_is_left_untouched(self, config_path: Path) -> None:
        config_path.write_text("this is = = not toml", encoding="utf-8")

        assert save_tool_groups({"browser"}) is False
        assert config_path.read_text(encoding="utf-8") == "this is = = not toml"

    def test_env_var_overrides_config(
        self, config_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        save_tool_groups({"browser"})
        monkeypatch.setenv(_env_vars.TOOL_GROUPS, "pr")

        assert enabled_groups() == {"pr"}

    def test_unknown_configured_names_are_ignored(
        self, config_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.TOOL_GROUPS, "browser,typo")

        assert enabled_groups() == {"browser"}


class TestToolsCommand:
    def test_status_lists_every_group_as_off_by_default(
        self, config_path: Path
    ) -> None:
        out = run_tools_command("/tools")

        for name in GROUP_NAMES:
            assert name in out
        assert "[on " not in out

    def test_enable_then_disable(self, config_path: Path) -> None:
        assert "browser, pr" in run_tools_command("/tools enable pr browser")
        assert enabled_groups() == {"browser", "pr"}
        assert "[on ] browser" in run_tools_command("/tools status")

        assert "Tool groups saved: pr." in run_tools_command("/tools disable browser")
        assert enabled_groups() == {"pr"}

    def test_change_says_it_applies_next_session(self, config_path: Path) -> None:
        assert "next session" in run_tools_command("/tools enable browser")

    def test_all_and_none(self, config_path: Path) -> None:
        run_tools_command("/tools all")
        assert enabled_groups() == set(GROUP_NAMES)

        run_tools_command("/tools none")
        assert enabled_groups() == frozenset()

    def test_unknown_group_changes_nothing(self, config_path: Path) -> None:
        out = run_tools_command("/tools enable browser nope")

        assert "Unknown tool group(s): nope" in out
        assert not config_path.exists()

    def test_unknown_subcommand_and_missing_names_show_usage(
        self, config_path: Path
    ) -> None:
        assert "Usage:" in run_tools_command("/tools frobnicate")
        assert "Usage:" in run_tools_command("/tools enable")

    def test_enable_edits_the_saved_set_not_an_env_override(
        self, config_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        save_tool_groups({"pr"})
        monkeypatch.setenv(_env_vars.TOOL_GROUPS, "all")

        out = run_tools_command("/tools enable browser")

        assert (
            tomllib.loads(config_path.read_text(encoding="utf-8"))["tools"]["groups"]
            == "browser,pr"
        )
        assert _env_vars.TOOL_GROUPS in out

    def test_works_without_the_leading_command_name(self, config_path: Path) -> None:
        run_tools_command("enable browser")

        assert enabled_groups() == {"browser"}


class TestAgentDefault:
    """The agent the CLI builds carries a group's tools only when the group is on."""

    @staticmethod
    def _bound_tools(tmp_path: Path) -> set[str]:
        from bog_agents_cli.tokens_audit_controller import audit_cli_agent

        audit = audit_cli_agent(harness_profile=None, cwd=tmp_path)
        return {tool["name"] for tool in audit.to_dict()["tools"]}

    def test_no_group_tools_by_default_and_core_tools_remain(
        self, config_path: Path, tmp_path: Path
    ) -> None:
        bound = self._bound_tools(tmp_path)
        every_group_tool = _tool_names(
            build_group_middleware(GROUP_NAMES, working_dir=tmp_path)
        )
        # `remember` is also a core tool (auto-memory); the `branches` group only shadows it.
        every_group_tool.discard("remember")

        assert not (bound & every_group_tool)
        assert {
            "read_file",
            "edit_file",
            "write_file",
            "grep",
            "glob",
            "task",
            "write_todos",
        } <= bound

    def test_an_enabled_group_binds_its_tools_and_no_other_group(
        self, config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_env_vars.TOOL_GROUPS, "browser")

        bound = self._bound_tools(tmp_path)

        assert (
            _tool_names(build_group_middleware({"browser"}, working_dir=tmp_path))
            <= bound
        )
        assert "create_pr" not in bound


class TestTextCommandDispatch:
    def test_tools_is_registered_as_a_text_command(self) -> None:
        from bog_agents_cli.commands import COMMAND_HANDLER_MAP
        from bog_agents_cli.commands._text import is_text_command, resolve_text_command

        ref = COMMAND_HANDLER_MAP["/tools"]

        assert is_text_command(ref)
        assert resolve_text_command(ref) is run_tools_command

    def test_bad_references_raise(self) -> None:
        from bog_agents_cli.commands._text import resolve_text_command

        with pytest.raises(ValueError, match="Malformed"):
            resolve_text_command("tool_groups:")
        with pytest.raises(ValueError, match="does not name a callable"):
            resolve_text_command("tool_groups:no_such_function")

    async def test_bound_handler_echoes_the_command_then_mounts_the_output(
        self, config_path: Path
    ) -> None:
        from bog_agents_cli.commands._text import bind_text_command
        from bog_agents_cli.widgets.messages import AppMessage, UserMessage

        mounted: list[Any] = []

        async def _mount(widget: Any) -> None:  # noqa: ANN401 - a Textual widget
            mounted.append(widget)

        handler = bind_text_command(
            SimpleNamespace(_mount_message=_mount), "tool_groups:run_tools_command"
        )
        await handler("/tools enable browser")

        assert [type(widget) for widget in mounted] == [UserMessage, AppMessage]
        assert enabled_groups() == {"browser"}

    def test_headless_twin_reports_enabled_groups(self, config_path: Path) -> None:
        from bog_agents_cli.headless_commands import HEADLESS_COMMANDS

        _description, handler = HEADLESS_COMMANDS["tools"]

        assert handler("enable browser").ok is True
        result = handler("")
        assert result.ok is True
        assert result.data is not None
        assert result.data["enabled"] == ["browser"]
        assert handler("enable nope").ok is False
