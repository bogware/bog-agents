"""Calls a local model makes with the wrong argument details run instead of costing a turn."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from bog_agents.backends import LocalShellBackend
from bog_agents.middleware.filesystem import FilesystemMiddleware

if TYPE_CHECKING:
    from pathlib import Path


class _Scripted(BaseChatModel):
    """Emits one scripted tool call per turn, then finishes."""

    calls: list[tuple[str, dict[str, Any]]]
    step: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _Scripted:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        index = self.step
        self.step += 1
        if index < len(self.calls):
            name, args = self.calls[index]
            message = AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"c{index}", "type": "tool_call"}])
        else:
            message = AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=message)])


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "a.py").write_text("\n".join(f"line {i}" for i in range(1, 41)) + "\n", encoding="utf-8")
    return tmp_path


def _run(project: Path, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    backend = LocalShellBackend(root_dir=project, virtual_mode=True)
    agent = create_agent(_Scripted(calls=calls), tools=[], middleware=[FilesystemMiddleware(backend=backend)])
    return agent.invoke({"messages": [HumanMessage("go")]})["messages"]


def _results(messages: list[Any]) -> list[str]:
    return [str(m.content) for m in messages if isinstance(m, ToolMessage)]


def test_read_file_called_with_path_reads_the_file(project: Path) -> None:
    (result,) = _results(_run(project, [("read_file", {"path": "/a.py", "limit": 3})]))

    assert "line 1" in result
    assert "line 3" in result
    assert "line 4" not in result
    assert "Field required" not in result


def test_a_line_range_returns_those_lines(project: Path) -> None:
    (result,) = _results(_run(project, [("read_file", {"path": "/a.py", "line_start": 5, "line_end": 8})]))

    assert [line.split("\t")[1] for line in result.splitlines()] == ["line 5", "line 6", "line 7", "line 8"]


def test_the_stored_call_carries_the_declared_names(project: Path) -> None:
    """Approval prompts, hooks and logs read the stored call, not what the model typed."""
    messages = _run(project, [("write_file", {"path": "/new.txt", "content": "hello"})])

    stored = next(m for m in messages if isinstance(m, AIMessage) and m.tool_calls).tool_calls[0]
    assert stored["args"] == {"file_path": "/new.txt", "content": "hello"}
    assert (project / "new.txt").read_text(encoding="utf-8") == "hello"


def test_edit_with_the_short_names_edits_the_file(project: Path) -> None:
    (result,) = _results(_run(project, [("edit_file", {"path": "/a.py", "old_str": "line 40", "new_str": "LAST"})]))

    assert "Error" not in result
    assert (project / "a.py").read_text(encoding="utf-8").rstrip().endswith("LAST")


def test_a_call_with_no_usable_name_still_gets_the_error(project: Path) -> None:
    (result,) = _results(_run(project, [("read_file", {"target": "/a.py"})]))

    assert "file_path" in result
    assert "Field required" in result


def test_a_zero_timeout_runs_with_the_backends_default(project: Path) -> None:
    """The tool's description offers 0; the local backend has no such mode."""
    (result,) = _results(_run(project, [("execute", {"command": "echo hi", "timeout": 0})]))

    assert "hi" in result
    assert "exit code 0" in result
    assert "timeout must be positive" not in result


def test_a_negative_timeout_is_still_refused(project: Path) -> None:
    (result,) = _results(_run(project, [("execute", {"command": "echo hi", "timeout": -5})]))

    assert result.startswith("Error: timeout must be non-negative")


async def test_the_async_path_does_the_same(project: Path) -> None:
    backend = LocalShellBackend(root_dir=project, virtual_mode=True)
    calls = [("read_file", {"path": "/a.py", "line_start": 2, "line_end": 2}), ("execute", {"command": "echo hi", "timeout": 0})]
    agent = create_agent(_Scripted(calls=calls), tools=[], middleware=[FilesystemMiddleware(backend=backend)])

    messages = (await agent.ainvoke({"messages": [HumanMessage("go")]}))["messages"]
    read, ran = _results(messages)

    assert read.split("\t")[1] == "line 2"
    assert "hi" in ran


def test_a_zero_timeout_refused_for_another_reason_is_not_run_again(project: Path) -> None:
    """Only a refusal of the timeout itself is retried: anything else may already have run."""
    from langchain.tools import ToolRuntime

    runs: list[str] = []

    class _Backend(LocalShellBackend):
        def execute(self, command: str, *, timeout: int | None = None, **kwargs: Any) -> Any:
            runs.append(command)
            msg = "command produced output this backend cannot decode"
            raise ValueError(msg)

    middleware = FilesystemMiddleware(backend=_Backend(root_dir=project, virtual_mode=True))
    execute = next(tool for tool in middleware.tools if tool.name == "execute")
    runtime = ToolRuntime(state={}, context=None, tool_call_id="c1", store=None, stream_writer=lambda _: None, config={})

    result = execute.invoke({"command": "echo hi", "timeout": 0, "runtime": runtime})

    assert runs == ["echo hi"]
    assert result == "Error: Invalid parameter. command produced output this backend cannot decode"
