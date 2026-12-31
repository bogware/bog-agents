"""Local-context detection inside a sandbox uses the sandbox's shell, not the host's."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bog_agents.backends.protocol import ExecuteResponse
from bog_agents.backends.sandbox import BaseSandbox

from bog_agents_cli import local_context
from bog_agents_cli.local_context import (
    DETECT_CONTEXT_SCRIPT,
    LocalContextMiddleware,
    _executes_on_this_machine,
)

if TYPE_CHECKING:
    import pytest
    from bog_agents.backends.protocol import FileDownloadResponse, FileUploadResponse


class _Sandbox(BaseSandbox):
    def __init__(self) -> None:
        self.commands: list[str] = []

    @property
    def id(self) -> str:
        return "sbx"

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        self.commands.append(command)
        return ExecuteResponse(output="## Local Context\ncwd: /workspace", exit_code=0)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return []

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return []


class _HostShell:
    def __init__(self) -> None:
        self.commands: list[str] = []

    def execute(self, command: str, **_: object) -> ExecuteResponse:
        self.commands.append(command)
        return ExecuteResponse(output="## Local Context", exit_code=0)


class _Composite:
    def __init__(self, default: object) -> None:
        self.default = default


def test_a_sandbox_does_not_execute_on_this_machine() -> None:
    assert _executes_on_this_machine(_Sandbox()) is False
    assert _executes_on_this_machine(_Composite(_Sandbox())) is False
    assert _executes_on_this_machine(_HostShell()) is True
    assert _executes_on_this_machine(_Composite(_HostShell())) is True


def test_on_a_windows_host_a_sandbox_gets_the_plain_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_context, "_IS_WINDOWS", True)

    def _no_bash() -> str | None:
        msg = "the host's bash must not be looked up for a sandbox"
        raise AssertionError(msg)

    monkeypatch.setattr(local_context, "_find_bash_on_windows", _no_bash)
    sandbox = _Sandbox()

    output = LocalContextMiddleware(backend=sandbox)._run_detect_script()

    assert sandbox.commands == [DETECT_CONTEXT_SCRIPT]
    assert output is not None
    assert "cwd: /workspace" in output


def test_on_a_windows_host_the_host_shell_still_goes_through_git_bash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_context, "_IS_WINDOWS", True)
    monkeypatch.setattr(
        local_context, "_find_bash_on_windows", lambda: r"C:\Git\bin\bash.exe"
    )
    host = _HostShell()

    LocalContextMiddleware(backend=host)._run_detect_script()

    assert len(host.commands) == 1
    assert host.commands[0].startswith('"C:/Git/bin/bash.exe" "')
    assert host.commands[0] != DETECT_CONTEXT_SCRIPT
