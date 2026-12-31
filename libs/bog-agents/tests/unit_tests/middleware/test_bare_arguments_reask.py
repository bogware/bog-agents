"""A reply that is nothing but a tool's arguments is put back to the model, never guessed at and run."""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from bog_agents.middleware.tool_call_parser import ToolCallParserMiddleware, bare_arguments_tool

RECORDED = '{"file_path":"/large_tool_results/call_q2l5avnm","limit":50,"offset":1400}'
"""The whole final message of a live `gpt-oss:20b` run through an OpenAI-compatible endpoint."""

READS: list[dict[str, Any]] = []


@tool
def read_file(file_path: str, offset: int = 0, limit: int = 100) -> str:
    """Read a file."""
    READS.append({"file_path": file_path, "offset": offset, "limit": limit})
    return "FAILED tests/test_billing.py::test_rounding"


@tool
def delete(file_path: str) -> str:
    """Delete a file."""
    return "deleted"


@tool
def ls(path: str) -> str:
    """List a directory."""
    return "[]"


@tool
def git_diff(path: str = "") -> str:
    """Show a diff."""
    return ""


@tool
def status() -> str:
    """Report status. Takes no arguments."""
    return "ok"


TOOLS = [read_file, delete, ls, git_diff, status]


class TestWhichToolTheArgumentsBelongTo:
    def test_the_recorded_reply_is_read_files_arguments(self) -> None:
        assert bare_arguments_tool(RECORDED, TOOLS) == "read_file"

    def test_surrounding_whitespace_is_ignored(self) -> None:
        assert bare_arguments_tool(f"\n  {RECORDED}\n", TOOLS) == "read_file"

    @pytest.mark.parametrize(
        "text",
        [
            '{"file_path": "/a.py"}',  # fits read_file and delete
            f"Let me read it. {RECORDED}",  # prose: this is an answer, or the error path's business
            f"{RECORDED} is what I would send.",
            '{"file_path": "/a.py", "encoding": "utf-8"}',  # a name no tool accepts
            '{"limit": 5}',  # the required argument is missing
            "{}",
            '{"file_path": "/a.py"',  # not JSON
            '["/a.py"]',
            '"/a.py"',
            "",
            "The answer is 42.",
        ],
    )
    def test_anything_less_certain_is_not_a_tool_call(self, text: str) -> None:
        assert bare_arguments_tool(text, TOOLS) is None

    def test_a_tool_with_no_required_argument_is_never_matched(self) -> None:
        """`{"path": "x"}` fits `git_diff` too, but only `ls` requires it: one candidate, not two."""
        assert bare_arguments_tool('{"path": "/src"}', [ls, git_diff]) == "ls"
        assert bare_arguments_tool('{"path": "/src"}', [git_diff]) is None

    def test_no_tools_means_no_match(self) -> None:
        assert bare_arguments_tool(RECORDED, []) is None

    def test_openai_style_tool_dicts_are_understood(self) -> None:
        spec = {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {"type": "object", "properties": {"file_path": {}, "limit": {}, "offset": {}}, "required": ["file_path"]},
            },
        }

        assert bare_arguments_tool(RECORDED, [spec]) == "read_file"


class _Scripted(BaseChatModel):
    """Replies with the next scripted message and records what it was sent."""

    replies: list[Any]
    seen: list[list[Any]] = []  # noqa: RUF012 - pydantic copies the default per instance

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _Scripted:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.seen.append(list(messages))
        reply = self.replies[len(self.seen) - 1]
        if isinstance(reply, Exception):
            raise reply
        return ChatResult(generations=[ChatGeneration(message=reply)])


def _call(args: dict[str, Any]) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "read_file", "args": args, "id": "c1", "type": "tool_call"}])


def _run(replies: list[Any]) -> tuple[_Scripted, list[Any]]:
    READS.clear()
    model = _Scripted(replies=replies, seen=[])
    agent = create_agent(model, tools=TOOLS, middleware=[ToolCallParserMiddleware()])
    return model, agent.invoke({"messages": [HumanMessage("which test failed?")]})["messages"]


def test_the_model_is_asked_once_and_makes_the_call_itself() -> None:
    args = {"file_path": "/large_tool_results/call_q2l5avnm", "limit": 50, "offset": 1400}
    model, messages = _run([AIMessage(content=RECORDED), _call(args), AIMessage(content="test_rounding failed.")])

    assert [args] == READS
    assert messages[-1].content == "test_rounding failed."
    # The second request showed the model its own reply and named the tool.
    asked = model.seen[1]
    assert asked[-2].content == RECORDED
    assert isinstance(asked[-1], HumanMessage)
    assert "`read_file`" in asked[-1].content
    assert RECORDED in asked[-1].content


def test_the_bare_reply_and_the_question_are_not_kept_in_the_conversation() -> None:
    args = {"file_path": "/a.py"}
    _, messages = _run([AIMessage(content='{"file_path": "/a.py", "limit": 5}'), _call(args), AIMessage(content="done")])

    assert [type(m).__name__ for m in messages] == ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage"]
    assert not any("matches the arguments" in str(m.content) for m in messages)


def test_nothing_is_run_on_the_strength_of_the_text_alone() -> None:
    """Asked, the model says it was an answer: no tool runs."""
    model, messages = _run([AIMessage(content=RECORDED), AIMessage(content="That JSON is the request I would send.")])

    assert READS == []
    assert len(model.seen) == 2
    assert messages[-1].content == "That JSON is the request I would send."
    assert not any(isinstance(m, ToolMessage) for m in messages)


def test_it_asks_only_once_per_model_call() -> None:
    model, messages = _run([AIMessage(content=RECORDED), AIMessage(content=RECORDED)])

    assert len(model.seen) == 2
    assert messages[-1].content == RECORDED
    assert READS == []


def test_a_failed_second_ask_leaves_the_first_reply_standing() -> None:
    model, messages = _run([AIMessage(content=RECORDED), RuntimeError("runtime went away")])

    assert len(model.seen) == 2
    assert messages[-1].content == RECORDED


@pytest.mark.parametrize(
    "content",
    ["The answer is 42.", '{"file_path": "/a.py"}', '{"total": 3, "failed": 1}', f"Here it is: {RECORDED}"],
)
def test_an_ordinary_reply_costs_no_second_call(content: str) -> None:
    model, messages = _run([AIMessage(content=content)])

    assert len(model.seen) == 1
    assert messages[-1].content == content


async def test_the_async_path_does_the_same() -> None:
    READS.clear()
    args = {"file_path": "/a.py", "limit": 5}
    model = _Scripted(replies=[AIMessage(content='{"file_path": "/a.py", "limit": 5}'), _call(args), AIMessage(content="done")], seen=[])
    agent = create_agent(model, tools=TOOLS, middleware=[ToolCallParserMiddleware()])

    messages = (await agent.ainvoke({"messages": [HumanMessage("go")]}))["messages"]

    assert READS == [{"file_path": "/a.py", "offset": 0, "limit": 5}]
    assert messages[-1].content == "done"
