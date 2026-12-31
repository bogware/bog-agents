"""The file tools accept the argument names models send; calls that already work are untouched."""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents.middleware.types import ExtendedModelResponse, ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from bog_agents.tools.arg_aliases import canonical_args, canonicalize_message, canonicalize_response


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "args": args, "id": "c1", "type": "tool_call"}


class TestRenames:
    @pytest.mark.parametrize("tool_name", ["read_file", "write_file", "edit_file", "delete"])
    @pytest.mark.parametrize("alias", ["path", "filepath", "filename", "file"])
    def test_a_file_tool_accepts_the_path_under_other_names(self, tool_name: str, alias: str) -> None:
        assert canonical_args(tool_name, {alias: "/src/app.py"}) == {"file_path": "/src/app.py"}

    def test_the_recorded_read_call_is_accepted(self) -> None:
        assert canonical_args("read_file", {"path": "/noisy.py", "offset": 0, "limit": 200}) == {"file_path": "/noisy.py", "offset": 0, "limit": 200}

    def test_edit_accepts_the_short_string_names(self) -> None:
        rewritten = canonical_args("edit_file", {"path": "/a.py", "old_str": "x", "new_str": "y", "replace_all": True})

        assert rewritten == {"file_path": "/a.py", "old_string": "x", "new_string": "y", "replace_all": True}

    def test_the_other_arguments_keep_their_order_and_values(self) -> None:
        rewritten = canonical_args("write_file", {"content": "hello", "path": "/a.txt"})

        assert rewritten == {"content": "hello", "file_path": "/a.txt"}
        assert list(rewritten or {}) == ["content", "file_path"]

    @pytest.mark.parametrize(
        ("tool_name", "args"),
        [
            ("read_file", {"file_path": "/a.py"}),
            ("read_file", {"file_path": "/a.py", "offset": 10, "limit": 5}),
            ("edit_file", {"file_path": "/a.py", "old_string": "x", "new_string": "y"}),
            ("ls", {"path": "/src"}),
            ("grep", {"pattern": "x", "path": "/src"}),
            ("execute", {"command": "ls"}),
            ("some_mcp_tool", {"path": "/x", "file": "y"}),
        ],
    )
    def test_a_call_that_already_fits_is_returned_unchanged(self, tool_name: str, args: dict[str, Any]) -> None:
        assert canonical_args(tool_name, args) is None

    def test_the_declared_name_wins_when_both_are_sent(self) -> None:
        assert canonical_args("read_file", {"file_path": "/real.py", "path": "/other.py"}) is None

    def test_a_tool_that_takes_path_is_not_given_file_path(self) -> None:
        assert canonical_args("ls", {"file_path": "/src"}) is None

    @pytest.mark.parametrize("args", [None, "not a dict", ["/a.py"]])
    def test_arguments_that_are_not_a_mapping_are_left_alone(self, args: object) -> None:
        assert canonical_args("read_file", args) is None


class TestLineRanges:
    @pytest.mark.parametrize(("start_key", "end_key"), [("line_start", "line_end"), ("start_line", "end_line")])
    def test_an_inclusive_one_indexed_range_becomes_offset_and_limit(self, start_key: str, end_key: str) -> None:
        rewritten = canonical_args("read_file", {"file_path": "/a.py", start_key: 5, end_key: 8})

        assert rewritten == {"file_path": "/a.py", "offset": 4, "limit": 4}

    def test_the_recorded_call_reads_the_first_thirty_lines(self) -> None:
        rewritten = canonical_args("read_file", {"path": "/large_tool_results/result-050b7f86", "line_start": 1, "line_end": 30})

        assert rewritten == {"file_path": "/large_tool_results/result-050b7f86", "offset": 0, "limit": 30}

    def test_a_start_alone_sets_only_the_offset(self) -> None:
        assert canonical_args("read_file", {"file_path": "/a.py", "start_line": 40}) == {"file_path": "/a.py", "offset": 39}

    def test_an_end_alone_reads_from_the_top(self) -> None:
        assert canonical_args("read_file", {"file_path": "/a.py", "end_line": 20}) == {"file_path": "/a.py", "limit": 20}

    def test_numbers_sent_as_strings_are_understood(self) -> None:
        assert canonical_args("read_file", {"file_path": "/a.py", "line_start": "5", "line_end": "8"}) == {
            "file_path": "/a.py",
            "offset": 4,
            "limit": 4,
        }

    def test_a_start_below_one_is_the_first_line(self) -> None:
        assert canonical_args("read_file", {"file_path": "/a.py", "line_start": 0, "line_end": 3}) == {"file_path": "/a.py", "offset": 0, "limit": 3}

    def test_an_end_before_the_start_sets_no_limit(self) -> None:
        assert canonical_args("read_file", {"file_path": "/a.py", "line_start": 9, "line_end": 3}) == {"file_path": "/a.py", "offset": 8}

    @pytest.mark.parametrize(
        "args",
        [
            {"file_path": "/a.py", "offset": 2, "line_end": 8},  # two vocabularies mixed
            {"file_path": "/a.py", "limit": 5, "line_start": 3},
            {"file_path": "/a.py", "line_start": "five"},
            {"file_path": "/a.py", "line_start": True},
            {"file_path": "/a.py", "line_start": 1, "line_end": 2.5},
        ],
    )
    def test_an_unclear_range_is_left_for_the_tool_to_judge(self, args: dict[str, Any]) -> None:
        assert canonical_args("read_file", args) is None

    def test_other_tools_do_not_get_line_ranges(self) -> None:
        assert canonical_args("edit_file", {"file_path": "/a.py", "old_string": "x", "new_string": "y", "line_start": 3}) is None


class TestMessagesAndResponses:
    def test_only_the_calls_that_need_it_change(self) -> None:
        message = AIMessage(content="", tool_calls=[_call("read_file", {"path": "/a.py"}), _call("ls", {"path": "/"})])

        rewritten = canonicalize_message(message)

        assert rewritten.tool_calls[0]["args"] == {"file_path": "/a.py"}
        assert rewritten.tool_calls[1]["args"] == {"path": "/"}
        assert rewritten.tool_calls[0]["id"] == "c1"
        assert message.tool_calls[0]["args"] == {"path": "/a.py"}  # the original is not mutated

    def test_a_message_with_nothing_to_change_is_the_same_object(self) -> None:
        message = AIMessage(content="done", tool_calls=[_call("ls", {"path": "/"})])

        assert canonicalize_message(message) is message
        assert canonicalize_response(message) is message

    def test_a_model_response_is_rewritten(self) -> None:
        response = ModelResponse(result=[AIMessage(content="", tool_calls=[_call("delete", {"path": "/a.py"})])], structured_response={"k": 1})

        rewritten = canonicalize_response(response)

        assert rewritten.result[0].tool_calls[0]["args"] == {"file_path": "/a.py"}
        assert rewritten.structured_response == {"k": 1}

    def test_an_extended_response_keeps_its_command(self) -> None:
        command = Command(update={"x": 1})
        inner = ModelResponse(result=[AIMessage(content="", tool_calls=[_call("read_file", {"file": "/a.py"})])])

        rewritten = canonicalize_response(ExtendedModelResponse(model_response=inner, command=command))

        assert rewritten.command is command
        assert rewritten.model_response.result[0].tool_calls[0]["args"] == {"file_path": "/a.py"}

    def test_responses_with_nothing_to_change_are_the_same_objects(self) -> None:
        plain = ModelResponse(result=[AIMessage(content="hi"), ToolMessage(content="x", tool_call_id="c")])
        extended = ExtendedModelResponse(model_response=plain, command=None)

        assert canonicalize_response(plain) is plain
        assert canonicalize_response(extended) is extended

    @pytest.mark.parametrize("value", [None, "text", 3, {"result": "x"}])
    def test_anything_else_passes_through(self, value: object) -> None:
        assert canonicalize_response(value) is value
