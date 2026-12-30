"""One set of path rules for a sandboxed session."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from bog_agents_cli import agent as agent_module
from bog_agents_cli.agent import (
    _is_local_model,
    _sandboxed_working_dir_section,
    get_system_prompt,
)
from bog_agents_cli.local_context import build_detect_script

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _section(prompt: str) -> str:
    start = prompt.index("### Current Working Directory")
    return prompt[start : prompt.index("### Skills Directory")]


class TestSandboxedPathRules:
    def test_the_file_tools_are_described_as_rooted_at_slash(
        self, tmp_path: Path
    ) -> None:
        section = _section(
            get_system_prompt("agent", cwd=tmp_path, sandboxed_paths=True)
        )

        assert f"Your project is at `{tmp_path}`" in section
        assert "see that directory as `/`" in section
        assert f"`{tmp_path / 'src' / 'app.py'}` is `/src/app.py`" in section

    def test_the_shell_is_told_apart_from_the_file_tools(self, tmp_path: Path) -> None:
        section = _section(
            get_system_prompt("agent", cwd=tmp_path, sandboxed_paths=True)
        )

        assert "Shell commands run inside the project directory" in section
        assert "`python src/app.py`" in section

    def test_it_no_longer_asks_for_real_absolute_paths(self, tmp_path: Path) -> None:
        prompt = get_system_prompt("agent", cwd=tmp_path, sandboxed_paths=True)

        assert "All file paths must be absolute paths" not in prompt
        assert "Never use relative paths" not in prompt
        assert "Always use absolute paths starting with /." not in prompt

    def test_an_unsandboxed_session_keeps_the_absolute_path_rules(
        self, tmp_path: Path
    ) -> None:
        section = _section(
            get_system_prompt("agent", cwd=tmp_path, sandboxed_paths=False)
        )

        assert "All file paths must be absolute paths" in section
        assert "see that directory as `/`" not in section

    def test_the_section_is_no_longer_than_the_one_it_replaces(
        self, tmp_path: Path
    ) -> None:
        sandboxed = _section(
            get_system_prompt("agent", cwd=tmp_path, sandboxed_paths=True)
        )
        absolute = _section(
            get_system_prompt("agent", cwd=tmp_path, sandboxed_paths=False)
        )

        assert len(sandboxed) <= len(absolute) + 40

    def test_the_section_ends_with_a_blank_line(self, tmp_path: Path) -> None:
        assert _sandboxed_working_dir_section(tmp_path).endswith("\n\n")

    def test_a_built_agent_gets_the_sandboxed_rules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}
        original = agent_module.get_system_prompt

        def _spy(*args: Any, **kwargs: Any) -> str:
            seen.update(kwargs)
            return original(*args, **kwargs)

        monkeypatch.setattr(agent_module, "get_system_prompt", _spy)
        monkeypatch.delenv("BOG_AGENTS_FS_UNSANDBOXED", raising=False)
        _build(tmp_path)
        assert seen["sandboxed_paths"] is True

        monkeypatch.setenv("BOG_AGENTS_FS_UNSANDBOXED", "1")
        _build(tmp_path)
        assert seen["sandboxed_paths"] is False


class TestEnvironmentProbe:
    def test_the_working_directory_is_asked_for_in_native_form(self) -> None:
        # Under Git Bash plain `pwd` prints `/c/Users/...` or `/tmp/...`, which
        # no Windows program, and none of the file tools, can open.
        assert 'CWD="$(pwd -W 2>/dev/null || pwd)"' in build_detect_script()


def _build(tmp_path: Path, model: Any = None) -> Any:  # noqa: ANN401 - a fake chat model / compiled graph
    from bog_agents.token_audit import RecordingChatModel

    from bog_agents_cli.agent import create_cli_agent

    return create_cli_agent(
        model=model or RecordingChatModel(),
        assistant_id="agent",
        auto_approve=True,
        cwd=tmp_path,
    )
