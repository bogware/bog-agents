"""A tool call the runtime could not parse is recovered instead of ending the turn.

The three error strings are copied from Ollama's HTTP 500 responses in recorded
`gpt-oss:20b` runs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from bog_agents.backends import FilesystemBackend
from bog_agents.middleware.filesystem import FilesystemMiddleware
from bog_agents.middleware.provider_retry import ProviderRetryMiddleware
from bog_agents.middleware.tool_call_parser import (
    ToolCallParserMiddleware,
    salvage_unparsed_tool_call,
    unparsed_tool_call_text,
)

if TYPE_CHECKING:
    from pathlib import Path

LIST_ERROR = (
    'error parsing tool call: raw=\'The path may differ. Let\'s list large_tool_results.{"path":"/large_tool_results"}\', '
    "err=invalid character 'T' looking for beginning of value (status code: 500)"
)
GREP_ERROR = (
    'error parsing tool call: raw=\'We need to find the failed test info. Search in file for "FAILED".'
    '{"path":"", "glob":"**/*.py","pattern":"FAILED","output_mode":"content"}\', '
    "err=invalid character 'W' looking for beginning of value (status code: 500)"
)
ANSWER_ERROR = (
    "error parsing tool call: raw='We need to report exactly which test failed. The noisy.py prints a line: "
    '"FAILED tests/test_billing.py::test_rounding - AssertionError: expected 19.99, got 20.0". '
    "That indicates the test test_rounding failed, expected 19.99, got 20.0.', "
    "err=invalid character 'W' looking for beginning of value (status code: 500)"
)


class RuntimeParseError(Exception):
    """Stands in for `ollama.ResponseError`: same text, same `status_code`."""

    status_code = 500


@pytest.fixture
def file_tools(tmp_path: Path) -> list[Any]:
    return list(FilesystemMiddleware(backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=True)).tools)


class TestReadingTheError:
    def test_the_text_keeps_the_models_own_apostrophes(self) -> None:
        raw = unparsed_tool_call_text(RuntimeParseError(LIST_ERROR))

        assert raw == 'The path may differ. Let\'s list large_tool_results.{"path":"/large_tool_results"}'

    @pytest.mark.parametrize("message", ["connection refused", "model 'x' not found (status code: 404)", ""])
    def test_any_other_failure_is_not_one(self, message: str) -> None:
        assert unparsed_tool_call_text(RuntimeParseError(message)) is None


class TestSalvage:
    def test_arguments_that_fit_one_tool_become_that_call(self, file_tools: list[Any]) -> None:
        message = salvage_unparsed_tool_call(unparsed_tool_call_text(RuntimeParseError(GREP_ERROR)) or "", file_tools)

        assert message is not None
        assert [call["name"] for call in message.tool_calls] == ["grep"]
        assert message.tool_calls[0]["args"] == {"path": "", "glob": "**/*.py", "pattern": "FAILED", "output_mode": "content"}
        assert message.content == 'We need to find the failed test info. Search in file for "FAILED".'

    def test_the_recorded_listing_call_is_recovered(self, file_tools: list[Any]) -> None:
        message = salvage_unparsed_tool_call(unparsed_tool_call_text(RuntimeParseError(LIST_ERROR)) or "", file_tools)

        assert message is not None
        assert [(call["name"], call["args"]) for call in message.tool_calls] == [("ls", {"path": "/large_tool_results"})]

    def test_prose_alone_is_the_models_reply(self, file_tools: list[Any]) -> None:
        message = salvage_unparsed_tool_call(unparsed_tool_call_text(RuntimeParseError(ANSWER_ERROR)) or "", file_tools)

        assert message is not None
        assert message.tool_calls == []
        assert "expected 19.99, got 20.0" in message.content

    def test_arguments_that_fit_two_tools_are_not_guessed_at(self) -> None:
        @tool
        def remove(path: str) -> str:
            """Remove a path."""
            return path

        @tool
        def show(path: str) -> str:
            """Show a path."""
            return path

        assert salvage_unparsed_tool_call('Do it.{"path": "/x"}', [remove, show]) is None

    @pytest.mark.parametrize(
        "raw",
        [
            'Read it.{"file_path": "/a.py", "no_such_argument": 1}',  # an argument no tool takes
            'Search.{"glob": "*.py"}',  # `grep` and `glob` both need a pattern
            "",
            "   ",
        ],
    )
    def test_unclear_intent_recovers_nothing(self, raw: str, file_tools: list[Any]) -> None:
        assert salvage_unparsed_tool_call(raw, file_tools) is None

    def test_tools_given_as_schemas_are_matched_too(self) -> None:
        schema = {"type": "function", "function": {"name": "lookup", "parameters": {"properties": {"q": {}}, "required": ["q"]}}}

        message = salvage_unparsed_tool_call('Look.{"q": "bog"}', [schema, {"type": "web_search_20250305"}])

        assert message is not None
        assert message.tool_calls[0]["name"] == "lookup"


class _Failing(BaseChatModel):
    """A chat model whose every call fails the way the runtime does."""

    error: str
    then: str = ""
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "failing"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _Failing:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.calls += 1
        if self.calls == 1 or not self.then:
            raise RuntimeParseError(self.error)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.then))])


@tool
def ls(path: str) -> str:
    """List a directory."""
    return f"listing of {path}"


class TestInTheGraph:
    @staticmethod
    def _run(model: _Failing, middleware: list[Any]) -> list[Any]:
        agent = create_agent(model, tools=[ls], middleware=middleware)
        return agent.invoke({"messages": [HumanMessage("What is in there?")]})["messages"]

    def test_the_recovered_call_runs_and_the_turn_goes_on(self) -> None:
        model = _Failing(error=LIST_ERROR, then="It holds one file.")

        messages = self._run(model, [ToolCallParserMiddleware()])

        assert [m.type for m in messages] == ["human", "ai", "tool", "ai"]
        assert messages[2].content == "listing of /large_tool_results"
        assert messages[-1].content == "It holds one file."

    def test_a_reply_written_as_a_tool_call_ends_the_turn_as_the_answer(self) -> None:
        messages = self._run(_Failing(error=ANSWER_ERROR), [ToolCallParserMiddleware()])

        assert [m.type for m in messages] == ["human", "ai"]
        assert "expected 19.99, got 20.0" in messages[-1].content

    def test_retries_come_first_and_recovery_is_the_last_resort(self) -> None:
        model = _Failing(error=ANSWER_ERROR)

        messages = self._run(model, [ToolCallParserMiddleware(), ProviderRetryMiddleware(max_attempts=3, initial_delay_s=0.0, max_delay_s=0.0)])

        assert model.calls == 3
        assert "expected 19.99, got 20.0" in messages[-1].content

    def test_a_retry_that_succeeds_is_used_as_it_is(self) -> None:
        model = _Failing(error=ANSWER_ERROR, then="The rounding test failed.")

        messages = self._run(model, [ToolCallParserMiddleware(), ProviderRetryMiddleware(max_attempts=3, initial_delay_s=0.0, max_delay_s=0.0)])

        assert model.calls == 2
        assert messages[-1].content == "The rounding test failed."

    def test_a_failure_that_cannot_be_recovered_still_raises(self) -> None:
        with pytest.raises(RuntimeParseError):
            self._run(_Failing(error="error parsing tool call: raw='Hm.{\"nope\": 1}', err=x (status code: 500)"), [ToolCallParserMiddleware()])

    def test_other_errors_pass_through_untouched(self) -> None:
        with pytest.raises(RuntimeParseError, match="connection refused"):
            self._run(_Failing(error="connection refused"), [ToolCallParserMiddleware()])
