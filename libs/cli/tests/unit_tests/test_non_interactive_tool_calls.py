"""Unit tests for tool-call capture in non-interactive structured output.

Exercises `_process_ai_message` / `StreamState` directly (no LangGraph server)
to confirm the agent's tool calls are recorded for the `--json` envelope and
de-duplicated by tool-call id.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from rich.console import Console

from bog_agents_cli.file_ops import FileOpTracker
from bog_agents_cli.non_interactive import (
    StreamState,
    _flush_pending_tool_calls,
    _process_ai_message,
    _process_message_chunk,
    _process_stream_chunk,
)

if TYPE_CHECKING:
    import pytest


def _ai_message_with_tool_calls(tool_calls: list[dict]) -> AIMessage:
    return AIMessage(content="", tool_calls=tool_calls)


def _parse_jsonl(captured: str) -> list[dict]:
    return [json.loads(line) for line in captured.splitlines() if line.strip()]


def test_tool_calls_recorded_in_state() -> None:
    """Completed tool calls land in `state.tool_calls` as name/args dicts."""
    state = StreamState()
    console = Console(stderr=True)
    msg = _ai_message_with_tool_calls(
        [
            {
                "name": "read_file",
                "args": {"file_path": "/a.txt"},
                "id": "c1",
                "type": "tool_call",
            },
            {
                "name": "write_file",
                "args": {"file_path": "/b.txt", "content": "x"},
                "id": "c2",
                "type": "tool_call",
            },
        ]
    )
    _process_ai_message(msg, state, console)

    assert [tc["name"] for tc in state.tool_calls] == ["read_file", "write_file"]
    assert state.tool_calls[0]["args"] == {"file_path": "/a.txt"}


def test_tool_calls_deduped_by_id() -> None:
    """The same tool-call id is not recorded twice across message chunks."""
    state = StreamState()
    console = Console(stderr=True)
    tc = {"name": "ls", "args": {"path": "/"}, "id": "dup", "type": "tool_call"}
    _process_ai_message(_ai_message_with_tool_calls([tc]), state, console)
    _process_ai_message(_ai_message_with_tool_calls([tc]), state, console)

    assert len(state.tool_calls) == 1
    assert state.tool_calls[0]["name"] == "ls"


def test_no_tool_calls_leaves_list_empty() -> None:
    """A plain text AIMessage records no tool calls."""
    state = StreamState()
    console = Console(stderr=True)
    _process_ai_message(AIMessage(content="just text"), state, console)
    assert state.tool_calls == []


def test_jsonl_emits_text_event(capsys: pytest.CaptureFixture[str]) -> None:
    """In jsonl mode, text content is emitted as a `text` event (not raw text)."""
    state = StreamState(output_format="jsonl")
    console = Console(stderr=True)
    _process_ai_message(AIMessage(content="hello world"), state, console)
    events = _parse_jsonl(capsys.readouterr().out)
    assert {"type": "text", "text": "hello world"} in events


def test_jsonl_emits_tool_call_event(capsys: pytest.CaptureFixture[str]) -> None:
    """In jsonl mode, a completed tool call is emitted as a `tool_call` event."""
    state = StreamState(output_format="jsonl")
    console = Console(stderr=True)
    msg = _ai_message_with_tool_calls(
        [
            {
                "name": "read_file",
                "args": {"file_path": "/a"},
                "id": "c1",
                "type": "tool_call",
            }
        ]
    )
    _process_ai_message(msg, state, console)
    events = _parse_jsonl(capsys.readouterr().out)
    tool_calls = [e for e in events if e.get("type") == "tool_call"]
    assert tool_calls == [
        {"type": "tool_call", "name": "read_file", "args": {"file_path": "/a"}}
    ]


def test_jsonl_emits_tool_result_event(capsys: pytest.CaptureFixture[str]) -> None:
    """In jsonl mode, a ToolMessage is emitted as a `tool_result` event."""
    state = StreamState(output_format="jsonl")
    console = Console(stderr=True)
    tracker = FileOpTracker(assistant_id="test", backend=None)
    tool_msg = ToolMessage(
        content="file contents", name="read_file", tool_call_id="c1", status="success"
    )
    _process_message_chunk((tool_msg, {}), state, console, tracker)
    events = _parse_jsonl(capsys.readouterr().out)
    results = [e for e in events if e.get("type") == "tool_result"]
    assert len(results) == 1
    assert results[0]["name"] == "read_file"
    assert results[0]["status"] == "success"
    assert "file contents" in results[0]["content"]


# ---------------------------------------------------------------------------
# Streamed calls: the first chunk has the name and id, the arguments follow.
# ---------------------------------------------------------------------------


def _streamed_call(call_id: str, name: str, fragments: list[str]) -> list[tuple]:
    """The `messages`-mode chunks a provider sends for one streamed tool call."""
    first = AIMessageChunk(
        content="",
        tool_call_chunks=[{"name": name, "args": "", "id": call_id, "index": 0}],
    )
    rest = [
        AIMessageChunk(
            content="",
            tool_call_chunks=[{"name": None, "args": text, "id": None, "index": 0}],
        )
        for text in fragments
    ]
    return [((), "messages", (chunk, {})) for chunk in [first, *rest]]


def _model_update(message: object) -> tuple:
    return ((), "updates", {"model": {"messages": [message]}})


def _feed(chunks: list[tuple], state: StreamState) -> None:
    console = Console(stderr=True)
    tracker = FileOpTracker(assistant_id=None)
    for chunk in chunks:
        _process_stream_chunk(chunk, state, console, tracker)


def test_a_streamed_call_is_recorded_with_its_whole_arguments() -> None:
    state = StreamState()
    whole = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "read_file",
                "args": {"file_path": "/a.txt", "limit": 400},
                "id": "c1",
                "type": "tool_call",
            }
        ],
    )

    _feed(
        _streamed_call(
            "c1", "read_file", ['{"file_path": "/a', '.txt", "limit": 400}']
        ),
        state,
    )
    assert state.tool_calls == [{"name": "read_file", "args": {}}]

    _feed([_model_update(whole)], state)

    assert state.tool_calls == [
        {"name": "read_file", "args": {"file_path": "/a.txt", "limit": 400}}
    ]


def test_a_streamed_call_emits_one_event_with_its_whole_arguments(
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = StreamState(output_format="jsonl")
    whole = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "execute",
                "args": {"command": "ls"},
                "id": "c1",
                "type": "tool_call",
            }
        ],
    )

    _feed(_streamed_call("c1", "execute", ['{"command":', ' "ls"}']), state)
    assert _parse_jsonl(capsys.readouterr().out) == []

    _feed([_model_update(whole), _model_update(whole)], state)

    assert _parse_jsonl(capsys.readouterr().out) == [
        {"type": "tool_call", "name": "execute", "args": {"command": "ls"}}
    ]


def test_a_call_that_arrives_in_one_chunk_keeps_its_arguments() -> None:
    """Ollama sends the whole call in a single chunk and the update may never differ."""
    state = StreamState()
    chunk = AIMessageChunk(
        content="",
        tool_call_chunks=[
            {"name": "ls", "args": '{"path": "/src"}', "id": "c1", "index": 0}
        ],
    )

    _feed([((), "messages", (chunk, {}))], state)
    _flush_pending_tool_calls(state)

    assert state.tool_calls == [{"name": "ls", "args": {"path": "/src"}}]


def test_an_update_from_the_server_path_completes_the_call_too() -> None:
    """Through the server the update carries plain dicts, not message objects."""
    state = StreamState()

    _feed(_streamed_call("c1", "grep", ['{"pattern": "TODO"}']), state)
    _feed(
        [
            _model_update(
                {
                    "type": "ai",
                    "content": "",
                    "tool_calls": [
                        {"name": "grep", "args": {"pattern": "TODO"}, "id": "c1"}
                    ],
                }
            )
        ],
        state,
    )

    assert state.tool_calls == [{"name": "grep", "args": {"pattern": "TODO"}}]


def test_history_replayed_on_an_update_is_not_recorded() -> None:
    """A node update can carry earlier turns (compaction, a resumed thread)."""
    state = StreamState()
    old = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "execute",
                "args": {"command": "rm -rf build"},
                "id": "old",
                "type": "tool_call",
            }
        ],
    )

    _feed([_model_update(old)], state)

    assert state.tool_calls == []


def test_calls_keep_the_order_they_were_made_in() -> None:
    state = StreamState()
    first = AIMessageChunk(
        content="",
        tool_call_chunks=[
            {"name": "read_file", "args": "", "id": "c1", "index": 0},
            {"name": "ls", "args": "", "id": "c2", "index": 1},
        ],
    )
    whole = AIMessage(
        content="",
        tool_calls=[
            {"name": "ls", "args": {"path": "/"}, "id": "c2", "type": "tool_call"},
            {
                "name": "read_file",
                "args": {"file_path": "/a"},
                "id": "c1",
                "type": "tool_call",
            },
        ],
    )

    _feed([((), "messages", (first, {})), _model_update(whole)], state)

    assert state.tool_calls == [
        {"name": "read_file", "args": {"file_path": "/a"}},
        {"name": "ls", "args": {"path": "/"}},
    ]


def test_a_tool_result_closes_a_call_no_update_completed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = StreamState(output_format="jsonl")
    chunk = AIMessageChunk(
        content="",
        tool_call_chunks=[
            {"name": "ls", "args": '{"path": "/src"}', "id": "c1", "index": 0}
        ],
    )
    result = ToolMessage(content="a.py", tool_call_id="c1", name="ls")

    _feed([((), "messages", (chunk, {})), ((), "messages", (result, {}))], state)

    events = _parse_jsonl(capsys.readouterr().out)
    assert [event["type"] for event in events] == ["tool_call", "tool_result"]
    assert events[0] == {"type": "tool_call", "name": "ls", "args": {"path": "/src"}}


def test_a_subagent_update_does_not_touch_the_main_record() -> None:
    state = StreamState()
    whole = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "task",
                "args": {"description": "find it"},
                "id": "c1",
                "type": "tool_call",
            }
        ],
    )

    _feed(_streamed_call("c1", "task", ['{"description": "find it"}']), state)
    _feed([(("tools:abc",), "updates", {"model": {"messages": [whole]}})], state)
    assert state.tool_calls == [{"name": "task", "args": {}}]

    _feed([_model_update(whole)], state)
    assert state.tool_calls == [{"name": "task", "args": {"description": "find it"}}]
