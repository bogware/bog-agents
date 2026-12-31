"""Non-interactive execution mode for bog-agents CLI.

Provides `run_non_interactive` which runs a single user task against the
agent graph, streams results to stdout, and exits with an appropriate code.

The agent runs inside a `langgraph dev` server subprocess, connected via
the `RemoteAgent` client (see `server_manager.server_session`).

Shell commands are gated by an optional allow-list (`--shell-allow-list`):

- Not set → shell disabled, all other tool calls auto-approved.
- `recommended` or explicit list → shell enabled, commands validated
    against the list; non-shell tools approved unconditionally.
- `all` → shell enabled, any command allowed, all tools auto-approved.

An optional quiet mode (`--quiet` / `-q`) redirects all console output to
stderr, leaving stdout exclusively for the agent's response text.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from bog_agents.git_env import hardened_git_env
from langchain.agents.middleware.human_in_the_loop import ActionRequest, HITLRequest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph.types import Command, Interrupt
from pydantic import TypeAdapter, ValidationError
from rich.console import Console
from rich.style import Style
from rich.text import Text

from bog_agents_cli.agent import DEFAULT_AGENT_NAME
from bog_agents_cli.config import (
    SHELL_ALLOW_ALL,
    SHELL_TOOL_NAMES,
    build_langsmith_thread_url,
    create_model_with_fallback as create_model,
    is_shell_command_allowed,
    settings,
)
from bog_agents_cli.file_ops import FileOpTracker
from bog_agents_cli.hooks import dispatch_hook, dispatch_hook_fire_and_forget
from bog_agents_cli.model_config import ModelConfigError
from bog_agents_cli.session_stats import (
    SessionStats,
    cache_counts,
    print_usage_table,
)
from bog_agents_cli.sessions import generate_thread_id
from bog_agents_cli.unicode_security import (
    check_url_safety,
    detect_dangerous_unicode,
    format_warning_detail,
    iter_string_values,
    looks_like_url_key,
    sanitize_control_chars,
    summarize_issues,
)

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

logger = logging.getLogger(__name__)


class HITLIterationLimitError(RuntimeError):
    """Raised when the HITL interrupt loop exceeds `_MAX_HITL_ITERATIONS` rounds."""


_HITL_REQUEST_ADAPTER = TypeAdapter(HITLRequest)

_STREAM_CHUNK_LENGTH = 3
"""Expected element counts for the tuples emitted by agent.astream.

Stream chunks are 3-tuples: (namespace, stream_mode, data).
"""

_MESSAGE_DATA_LENGTH = 2
"""Message-mode data is a 2-tuple: (message_obj, metadata)."""

_MAX_HITL_ITERATIONS = 50
"""Safety cap on the number of HITL interrupt round-trips to prevent infinite
loops (e.g. when the agent keeps retrying rejected commands)."""


_DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS: float | None = None
"""H2: cap on the gap between agent-stream chunks — DISABLED by default.

This is the headless (`-p`) counterpart of the SSE read deadline, and
it has the same flaw a finite value cannot escape: a long tool call
(a 30-minute build, a deep-research subagent) legitimately emits no
stream chunks for its whole duration, so any per-chunk cap shorter
than the longest tool call cancels real work — and `asyncio.wait_for`
cancels the stream destructively when it fires.

Disabled by default. The genuine-hang backstops still apply:

- The remote path (`RemoteAgent.astream`) carries a liveness watchdog
  that side-channels the server during silence and aborts only when
  the server is confirmed unreachable.
- The model HTTP call keeps its own read deadline at the httpx layer,
  so a wedged provider still surfaces.
- CI runners impose their own job-level timeout.

Set ``BOG_AGENTS_STREAM_CHUNK_TIMEOUT_SECONDS`` to a positive number to
re-impose a hard per-chunk cap (useful for tightly-bounded CI jobs).
"""


def _resolve_stream_chunk_timeout() -> float | None:
    """Read ``BOG_AGENTS_STREAM_CHUNK_TIMEOUT_SECONDS``.

    Returns:
        Float seconds, or ``None`` (env var ``0`` / ``none`` / ``off``)
        for no cap. Invalid values silently fall back to the default.
    """
    import os

    raw = (os.environ.get("BOG_AGENTS_STREAM_CHUNK_TIMEOUT_SECONDS") or "").strip()
    if not raw:
        return _DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS
    if raw.lower() in ("0", "none", "off", "false"):
        return None
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS
    if value <= 0:
        return None
    return value


def _write_text(text: str) -> None:
    r"""Write agent response text to stdout (without a trailing newline).

    Uses `sys.stdout` directly (rather than the Rich Console) so that agent
    response text always appears on stdout, even in quiet mode where the
    Console is redirected to stderr.

    This is the single raw-stdout sink for untrusted model/tool output, so
    the text is run through `sanitize_control_chars` first: a malicious tool
    result (or a model echoing one) can otherwise emit terminal escape
    sequences — e.g. an OSC 52 clipboard-write to hijack the user's
    clipboard, or CSI codes to spoof output — straight into the operator's
    terminal. `\t`, `\n`, and `\r` are preserved; ordinary Unicode is
    untouched.

    Args:
        text: The text string to write.
    """
    sys.stdout.write(sanitize_control_chars(text))
    sys.stdout.flush()


def _write_newline() -> None:
    """Write a newline to stdout (and flush)."""
    sys.stdout.write("\n")
    sys.stdout.flush()


def _emit_jsonl(event: dict[str, Any]) -> None:
    """Write a single JSON object to stdout as one line (newline-terminated).

    Used by the `jsonl` (stream-json) output format so a programmatic driver
    can consume one event per line as the agent runs.

    Args:
        event: The event payload to serialize. Must be JSON-serializable.
    """
    import json

    sys.stdout.write(json.dumps(event, default=str) + "\n")
    sys.stdout.flush()


@dataclass
class StreamState:
    """Mutable state accumulated while iterating over the agent stream."""

    quiet: bool = False
    """When `True`, diagnostic formatting that would otherwise go to stdout
    (e.g. separator newlines before tool notifications) is suppressed so that
    stdout contains only agent response text."""

    stream: bool = True
    """When `True` (default), text chunks are written to stdout as they arrive.

    When `False`, text is buffered in `full_response` and flushed after the
    agent finishes.
    """

    output_format: str = "text"
    """Output format: `"text"` (human stream), `"json"` (single buffered
    envelope), or `"jsonl"` (one JSON event per line as the run progresses)."""

    full_response: list[str] = field(default_factory=list)
    """Accumulated text fragments from the AI message stream."""

    tool_call_buffers: dict[int | str, dict[str, str | None]] = field(
        default_factory=dict
    )
    """Maps a tool-call index or ID to its name/ID metadata for in-progress
    tool calls."""

    edited_paths: list[str] = field(default_factory=list)
    """Ordered, de-duplicated list of file paths the agent wrote or edited
    during this run. Populated from tool_call blocks for
    write_file / edit_file / multi_edit_file. Used to scope --auto-commit
    to only the files the agent actually touched (Fix #25)."""

    pending_interrupts: dict[str, HITLRequest] = field(default_factory=dict)
    """Maps interrupt IDs to their validated HITL requests that are awaiting
    decisions."""

    hitl_response: dict[str, dict[str, list[dict[str, str]]]] = field(
        default_factory=dict
    )
    """Maps interrupt IDs to dicts containing a `'decisions'` key with a list of
    decision dicts (each having a `'type'` key of `'approve'` or `'reject'`).

    Used to resume the agent after HITL processing.
    """

    malformed_rejects: dict[str, dict[str, list[dict[str, str]]]] = field(
        default_factory=dict
    )
    """Fail-closed reject decisions for malformed HITL interrupts, keyed by
    interrupt ID.

    Kept separate from `hitl_response` because that dict is cleared at the top
    of every resume round in `_run_agent_loop`; a reject staged here survives
    the clear and is merged into the resume `Command` exactly once (then
    cleared) so a malformed tool-approval request is *rejected* rather than
    silently wedging the run.
    """

    interrupt_occurred: bool = False
    """Flag indicating whether any HITL interrupt was received during the
    current stream pass."""

    stats: SessionStats = field(default_factory=SessionStats)
    """Accumulated model usage stats for this stream."""

    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    """Ordered, de-duplicated record of tool calls the agent made this run.

    Each entry is `{"name": str, "args": dict}`. Recorded when a call first
    appears in the stream and completed in place once its arguments are whole
    (see `_record_tool_call`), then surfaced in the `--json` / `--jsonl`
    output so programmatic drivers can see what the agent did, not just its
    final text. De-duplicated by tool-call id."""

    _seen_tool_call_ids: set[str] = field(default_factory=set)
    """Internal: tool-call ids already recorded in `tool_calls` (dedupe)."""

    _pending_tool_calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Internal: entries of `tool_calls`, by id, whose arguments are still streaming."""


@dataclass
class ThreadUrlLookupState:
    """Best-effort background LangSmith thread URL lookup state.

    Thread safety: the background thread sets `url` then calls `done.set()`.
    Consumers must check `done.is_set()` before reading `url`.
    """

    done: threading.Event = field(default_factory=threading.Event)
    url: str | None = None


def _start_langsmith_thread_url_lookup(thread_id: str) -> ThreadUrlLookupState:
    """Start background LangSmith URL resolution without blocking.

    Args:
        thread_id: Thread identifier to resolve.

    Returns:
        Mutable lookup state whose completion can be checked later.
    """
    state = ThreadUrlLookupState()

    def _resolve() -> None:
        try:
            state.url = build_langsmith_thread_url(thread_id)
        except Exception:  # build_langsmith_thread_url already handles known errors
            logger.debug(
                "Could not resolve LangSmith thread URL for '%s'",
                thread_id,
                exc_info=True,
            )
        finally:
            state.done.set()

    threading.Thread(target=_resolve, daemon=True).start()
    return state


def _process_interrupts(
    data: dict[str, list[Interrupt]],
    state: StreamState,
    console: Console,
) -> None:
    """Extract HITL interrupts from an `updates` chunk and record them.

    Args:
        data: The `updates` dict that contains an `__interrupt__` key.
        state: Stream state to update with new pending interrupts.
        console: Rich console for user-visible warnings.
    """
    interrupts = data["__interrupt__"]
    if interrupts:
        for interrupt_obj in interrupts:
            try:
                validated_request = _HITL_REQUEST_ADAPTER.validate_python(
                    interrupt_obj.value
                )
            except ValidationError:
                logger.warning(
                    "Rejecting malformed HITL interrupt %s (raw value: %r)",
                    interrupt_obj.id,
                    interrupt_obj.value,
                )
                console.print(
                    f"[yellow]Warning: Received malformed tool approval "
                    f"request (interrupt {interrupt_obj.id}). Rejecting.[/yellow]"
                )
                # Fail-closed: record a reject decision for malformed
                # interrupts AND mark that an interrupt occurred so the resume
                # loop actually runs. The reject is staged in
                # `malformed_rejects` (not `hitl_response`) because
                # `_run_agent_loop` clears `hitl_response` at the top of each
                # resume round — writing here directly would be wiped before
                # the Command(resume=...) is built, leaving the graph paused
                # and wedging the unattended run.
                state.malformed_rejects[interrupt_obj.id] = {
                    "decisions": [{"type": "reject", "message": "Malformed interrupt"}]
                }
                state.interrupt_occurred = True
                continue
            state.pending_interrupts[interrupt_obj.id] = validated_request
            state.interrupt_occurred = True
            dispatch_hook_fire_and_forget("input.required", {})


def _record_tool_call(
    tool_call: object, state: StreamState, *, complete: bool, known_only: bool = False
) -> None:
    """Record one tool call for the `--json` / `--jsonl` output.

    A streamed call arrives in pieces: the first chunk carries the name and id
    with empty arguments, later chunks carry argument fragments, and the whole
    call appears on the model node's update. Recording the first sighting, as
    this used to, reported every call with `"args": {}`. The entry is created
    at first sight, to keep the order, and its arguments are filled in when a
    complete version arrives; the JSONL `tool_call` event is emitted then.

    Args:
        tool_call: A `tool_calls` entry (`name`, `args`, `id`).
        state: Stream state holding the record.
        complete: Whether `tool_call` carries the whole arguments (a full
            message or a node update) rather than a streamed fragment.
        known_only: Ignore a call this run has not seen streaming. Node updates
            can replay earlier history (compaction, a resumed thread).
    """
    if not isinstance(tool_call, dict):
        return
    name = tool_call.get("name")
    raw_id = tool_call.get("id")
    call_id = raw_id if isinstance(raw_id, str) and raw_id else None
    args = tool_call.get("args")
    args = args if isinstance(args, dict) else {}

    if call_id is not None and call_id in state._seen_tool_call_ids:
        entry = state._pending_tool_calls.get(call_id)
        if entry is None:
            return
        if args:
            entry["args"] = args
        if complete:
            _finish_tool_call(call_id, state)
        return
    if known_only or not name:
        return

    entry = {"name": name, "args": args}
    state.tool_calls.append(entry)
    if call_id is None:
        # No id to match a later, complete version against.
        if state.output_format == "jsonl":
            _emit_jsonl({"type": "tool_call", **entry})
        return
    state._seen_tool_call_ids.add(call_id)
    state._pending_tool_calls[call_id] = entry
    if complete:
        _finish_tool_call(call_id, state)


def _finish_tool_call(call_id: str, state: StreamState) -> None:
    """Emit the JSONL `tool_call` event for a recorded call whose arguments are final."""
    entry = state._pending_tool_calls.pop(call_id, None)
    if entry is not None and state.output_format == "jsonl":
        _emit_jsonl({"type": "tool_call", **entry})


def _flush_pending_tool_calls(state: StreamState) -> None:
    """Emit any call still waiting for complete arguments, with what was streamed."""
    for call_id in list(state._pending_tool_calls):
        _finish_tool_call(call_id, state)


def _complete_tool_calls_from_update(data: dict[str, Any], state: StreamState) -> None:
    """Fill in streamed tool calls from the whole messages on a node update.

    Args:
        data: An `updates`-mode payload, `{node_name: {"messages": [...]}}`.
        state: Stream state holding the record.
    """
    for node_update in data.values():
        if not isinstance(node_update, dict):
            continue
        messages = node_update.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if isinstance(message, dict):
                tool_calls = message.get("tool_calls")
            else:
                tool_calls = getattr(message, "tool_calls", None)
            for tool_call in tool_calls or []:
                _record_tool_call(tool_call, state, complete=True, known_only=True)


def _process_ai_message(
    message_obj: AIMessage,
    state: StreamState,
    console: Console,
) -> None:
    """Extract text and tool-call blocks from an AI message and render them.

    When streaming is enabled, text blocks are written to stdout immediately;
    otherwise they are accumulated in `state.full_response` for deferred
    output. Tool-call blocks are buffered and their names are printed to the
    console.

    Args:
        message_obj: The `AIMessage` received from the stream.
        state: Stream state for accumulating response text and tool-call buffers.
        console: Rich console for formatted output.
    """
    # Extract token usage for stats accumulation
    usage = getattr(message_obj, "usage_metadata", None)
    if usage:
        input_toks = usage.get("input_tokens", 0)
        output_toks = usage.get("output_tokens", 0)
        total_toks = usage.get("total_tokens", 0)
        active_model = settings.model_name or ""
        if input_toks or output_toks:
            cache_read, cache_write = cache_counts(usage)
            state.stats.record_request(
                active_model,
                input_toks,
                output_toks,
                cache_read=cache_read,
                cache_write=cache_write,
            )
        elif total_toks:
            state.stats.record_request(active_model, total_toks, 0)

    # Capture file paths from the AIMessage's complete `tool_calls` list.
    # langchain populates this once a tool-call's args have fully streamed,
    # which is the only reliable place to read complete args (the per-chunk
    # tool_call_chunk blocks only carry partial JSON fragments).
    completed_tool_calls = getattr(message_obj, "tool_calls", None) or []
    # Record every tool call (name + args) once, keyed by id, so the
    # structured (`--json` / `--jsonl`) output can report the agent's actions.
    # A streamed chunk is only a fragment; the node update completes it.
    is_whole_message = not isinstance(message_obj, AIMessageChunk)
    for tc in completed_tool_calls:
        _record_tool_call(tc, state, complete=is_whole_message)
    for tc in completed_tool_calls:
        if not isinstance(tc, dict):
            continue
        if tc.get("name") not in {"write_file", "edit_file", "multi_edit_file"}:
            continue
        args = tc.get("args") or {}
        if not isinstance(args, dict):
            continue
        candidate = args.get("file_path") or args.get("path")
        if (
            isinstance(candidate, str)
            and candidate
            and candidate not in state.edited_paths
        ):
            state.edited_paths.append(candidate)

    if not hasattr(message_obj, "content_blocks"):
        logger.debug("AIMessage missing content_blocks attribute, skipping")
        return
    for block in message_obj.content_blocks:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text", "")
            if text:
                if state.output_format == "jsonl":
                    _emit_jsonl({"type": "text", "text": text})
                elif state.stream:
                    _write_text(text)
                state.full_response.append(text)
        elif block_type in {"tool_call_chunk", "tool_call"}:
            chunk_name = block.get("name")
            chunk_id = block.get("id")
            chunk_index = block.get("index")

            if chunk_index is not None:
                buffer_key: int | str = chunk_index
            elif chunk_id is not None:
                buffer_key = chunk_id
            else:
                buffer_key = f"unknown-{len(state.tool_call_buffers)}"

            if buffer_key not in state.tool_call_buffers:
                state.tool_call_buffers[buffer_key] = {"name": None, "id": None}
            if chunk_name:
                state.tool_call_buffers[buffer_key]["name"] = chunk_name
                if state.full_response and not state.quiet:
                    _write_newline()
                console.print(f"[dim]🔧 Calling tool: {chunk_name}[/dim]")

            # Track file paths the agent is editing so --auto-commit can
            # scope `git add` precisely (Fix #25). The block_type
            # "tool_call" carries args; "tool_call_chunk" usually doesn't,
            # so we only look at the complete-call shape.
            if block_type == "tool_call" and chunk_name in {
                "write_file",
                "edit_file",
                "multi_edit_file",
            }:
                args = block.get("args") or {}
                if isinstance(args, dict):
                    candidate = args.get("file_path") or args.get("path")
                    if (
                        isinstance(candidate, str)
                        and candidate
                        and candidate not in state.edited_paths
                    ):
                        state.edited_paths.append(candidate)


def _process_message_chunk(
    data: tuple[AIMessage | ToolMessage, dict[str, str]],
    state: StreamState,
    console: Console,
    file_op_tracker: FileOpTracker,
) -> None:
    """Handle a `messages`-mode chunk from the stream.

    Dispatches to AI-message or tool-message processing depending on the
    message type.

    Args:
        data: A 2-tuple of `(message_obj, metadata)` from the messages
            stream mode.
        state: Shared stream state.
        console: Rich console for formatted output.
        file_op_tracker: Tracker for file-operation diffs.
    """
    if not isinstance(data, tuple) or len(data) != _MESSAGE_DATA_LENGTH:
        logger.debug(
            "Unexpected message-mode data (type=%s), skipping", type(data).__name__
        )
        return

    message_obj, metadata = data

    # The summarization middleware injects synthetic messages to compress
    # conversation history for the LLM. These are internal bookkeeping and
    # should not be rendered to the user.
    if metadata and metadata.get("lc_source") == "summarization":
        return

    if isinstance(message_obj, AIMessage):
        _process_ai_message(message_obj, state, console)
    elif isinstance(message_obj, ToolMessage):
        # The call is running or done: its arguments will not change now.
        result_for = getattr(message_obj, "tool_call_id", None)
        if isinstance(result_for, str):
            _finish_tool_call(result_for, state)
        if state.output_format == "jsonl":
            content = message_obj.content
            if isinstance(content, list):
                content = " ".join(str(c) for c in content)
            _emit_jsonl(
                {
                    "type": "tool_result",
                    "name": message_obj.name,
                    "status": getattr(message_obj, "status", "success"),
                    "content": str(content)[:4000],
                }
            )
        record = file_op_tracker.complete_with_message(message_obj)
        if record and record.diff:
            console.print(f"[dim]📝 {record.display_path}[/dim]")


_FILE_EDIT_TOOL_NAMES = frozenset({"write_file", "edit_file", "multi_edit_file"})


def _git_dirty_paths_sync(cwd: Path) -> set[str]:
    """Return the set of paths that `git status --porcelain` reports as dirty.

    Synchronous (subprocess.run) by design: the previous async variant used
    `asyncio.create_subprocess_exec("git", ..., env=hardened_git_env())` which on Windows fails to
    locate `git.exe` reliably without an absolute path, returning an empty
    set silently and breaking the `--auto-commit` scope (Fix #25). Routing
    through `shutil.which()` + `subprocess.run()` is what the rest of the
    auto_commit module already uses and works cross-platform.

    Args:
        cwd: Repo root to query.

    Returns:
        Set of paths (repo-relative) that `git status --porcelain` reports
        as dirty. Empty set when git isn't installed, the directory isn't
        a repo, or anything else goes wrong.
    """
    import shutil
    import subprocess  # noqa: S404 — git is invoked with shutil.which-resolved absolute path, no shell

    git_exe = shutil.which("git")
    if git_exe is None:
        return set()
    try:
        proc = subprocess.run(  # noqa: S603
            [git_exe, "status", "--porcelain"],
            cwd=str(cwd),
            capture_output=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=hardened_git_env(),
        )
    except (subprocess.SubprocessError, OSError):
        return set()
    if proc.returncode != 0:
        return set()

    paths: set[str] = set()
    for raw_line in (proc.stdout or "").splitlines():
        # Porcelain v1 lines are 'XY <path>' (and 'XY <orig> -> <new>'
        # for renames). Strip the 2-char status + space, take the
        # rename-target if present.
        if len(raw_line) < 4:
            continue
        path = raw_line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"')
        if path:
            paths.add(path)
    return paths


async def _git_dirty_paths(cwd: Path) -> set[str]:
    """Async-compatible wrapper around _git_dirty_paths_sync.

    Runs the synchronous subprocess in a worker thread so the event loop
    isn't blocked. Kept as `async` so callers don't need to change.
    """
    import asyncio

    return await asyncio.to_thread(_git_dirty_paths_sync, cwd)


def _record_edited_path_from_args(args: object, state: StreamState) -> None:
    """Append the file_path from a tool-call args dict to state.edited_paths."""
    if not isinstance(args, dict):
        return
    candidate = args.get("file_path") or args.get("path")
    if isinstance(candidate, str) and candidate and candidate not in state.edited_paths:
        state.edited_paths.append(candidate)


def _capture_edited_paths(stream_mode: str, data: object, state: StreamState) -> None:
    """Scan a stream chunk for file-editing tool calls and record their paths.

    Looks at three places langgraph emits tool-call args:

    1. `messages` mode: AIMessage.tool_calls (complete-args list).
    2. `updates` mode: each node update may contain a 'messages' list whose
       AIMessages also expose tool_calls.
    3. Both shapes: AIMessage.content_blocks may contain `tool_call` blocks
       with full args (the streaming `tool_call_chunk` form is only
       fragments, so we ignore it for path capture).

    Args:
        stream_mode: Stream mode label from the chunk tuple.
        data: Raw chunk payload.
        state: StreamState to populate.
    """
    # 1. messages mode -> (msg_obj, metadata)
    if (
        stream_mode == "messages"
        and isinstance(data, tuple)
        and len(data) == _MESSAGE_DATA_LENGTH
    ):
        _scan_message_for_edits(data[0], state)
        return

    # 2. updates mode -> {node_name: {messages: [...]}}
    if stream_mode == "updates" and isinstance(data, dict):
        for node_update in data.values():
            if not isinstance(node_update, dict):
                continue
            for msg in node_update.get("messages") or []:
                _scan_message_for_edits(msg, state)


def _scan_message_for_edits(msg: object, state: StreamState) -> None:
    """Pull edited file_path values out of a single AIMessage's tool calls."""
    if not isinstance(msg, AIMessage):
        return
    for tc in getattr(msg, "tool_calls", None) or []:
        if not isinstance(tc, dict):
            continue
        if tc.get("name") in _FILE_EDIT_TOOL_NAMES:
            _record_edited_path_from_args(tc.get("args"), state)
    # Some streams only populate content_blocks, not the tool_calls list.
    for block in getattr(msg, "content_blocks", None) or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "tool_call":
            continue
        if block.get("name") in _FILE_EDIT_TOOL_NAMES:
            _record_edited_path_from_args(block.get("args"), state)


def _process_stream_chunk(
    chunk: object,
    state: StreamState,
    console: Console,
    file_op_tracker: FileOpTracker,
) -> None:
    """Route a single raw stream chunk to the appropriate handler.

    Only main-agent chunks are processed; sub-agent output is ignored so
    that only top-level content is rendered.

    Args:
        chunk: A raw element yielded by `agent.astream`.

            Expected to be a 3-tuple `(namespace, stream_mode, data)` for
            main-agent output.
        state: Shared stream state.
        console: Rich console for formatted output.
        file_op_tracker: Tracker for file-operation diffs.
    """
    if not isinstance(chunk, tuple) or len(chunk) != _STREAM_CHUNK_LENGTH:
        logger.debug(
            "Unexpected stream chunk (type=%s), skipping", type(chunk).__name__
        )
        return

    namespace, stream_mode, data = chunk
    is_main_agent = not namespace

    # Best-effort: capture edited file paths from the stream so
    # --auto-commit can scope `git add` precisely. The cross-namespace
    # scan covers both messages-mode and updates-mode payloads. When the
    # langgraph dev server flattens or rewraps messages such that args
    # never reach us, we still have a porcelain-diff fallback in
    # run_non_interactive itself (Fix #25).
    _capture_edited_paths(stream_mode, data, state)

    if not is_main_agent:
        return

    if stream_mode == "updates" and isinstance(data, dict) and "__interrupt__" in data:
        _process_interrupts(cast("dict[str, list[Interrupt]]", data), state, console)
    elif stream_mode == "updates" and isinstance(data, dict):
        _complete_tool_calls_from_update(data, state)
    elif stream_mode == "messages":
        _process_message_chunk(
            cast("tuple[AIMessage | ToolMessage, dict[str, str]]", data),
            state,
            console,
            file_op_tracker,
        )


def _make_hitl_decision(
    action_request: ActionRequest, console: Console
) -> dict[str, str]:
    """Decide whether to approve or reject a single action request.

    This function is only invoked when a restrictive shell allow-list is
    configured (not `all`). When shell is disabled or unrestricted,
    `interrupt_on` is empty and this function is bypassed entirely.

    Shell tools are always gated: if an allow-list is configured, the command
    is validated against it; if no allow-list is configured, shell commands
    are rejected outright (defense-in-depth — the caller should disable
    shell tools when no allow-list is present, but this function fails
    closed regardless). Non-shell tools are approved unconditionally.

    Args:
        action_request: The action-request dict emitted by the HITL middleware.

            Must contain at least a `name` key.
        console: Rich console for status output.

    Returns:
        Decision dict with a `type` key (`"approve"` or `"reject"`)
            and an optional `message` key with a human-readable explanation.
    """
    for warning in _collect_action_request_warnings(action_request):
        console.print(f"[yellow]Warning:[/yellow] {warning}")

    action_name = action_request.get("name", "")

    if action_name in SHELL_TOOL_NAMES:
        if not settings.shell_allow_list:
            command = action_request.get("args", {}).get("command", "")
            console.print(
                f"\n[red]Shell command rejected (no allow-list configured): "
                f"{command}[/red]"
            )
            return {
                "type": "reject",
                "message": (
                    "Shell commands are not permitted in non-interactive mode "
                    "without a --shell-allow-list. Use --shell-allow-list to "
                    "specify allowed commands."
                ),
            }

        command = action_request.get("args", {}).get("command", "")

        if is_shell_command_allowed(command, settings.shell_allow_list):
            console.print(f"[dim]✓ Auto-approved: {command}[/dim]")
            return {"type": "approve"}

        allowed_list_str = ", ".join(settings.shell_allow_list)
        console.print(f"\n[red]Shell command rejected:[/red] {command}")
        console.print(f"[yellow]Allowed commands:[/yellow] {allowed_list_str}")
        return {
            "type": "reject",
            "message": (
                f"Command '{command}' is not in the allow-list. "
                f"Allowed commands: {allowed_list_str}. "
                f"Please use allowed commands or try another approach."
            ),
        }

    console.print(f"[dim]✓ Auto-approved action: {action_name}[/dim]")
    return {"type": "approve"}


def _collect_action_request_warnings(action_request: ActionRequest) -> list[str]:
    """Collect Unicode/URL safety warnings for one action request.

    Recursively inspects all nested string values in action arguments.

    Returns:
        Warning messages for suspicious values in action arguments.
    """
    warnings: list[str] = []
    args = action_request.get("args", {})
    if not isinstance(args, dict):
        return warnings

    tool_name = str(action_request.get("name", "unknown"))

    for arg_path, text in iter_string_values(args):
        issues = detect_dangerous_unicode(text)
        if issues:
            warnings.append(
                f"{tool_name}.{arg_path} contains hidden Unicode "
                f"({summarize_issues(issues)})"
            )

        if looks_like_url_key(arg_path):
            safety = check_url_safety(text)
            if safety.safe:
                continue
            detail = format_warning_detail(safety.warnings)
            if safety.decoded_domain:
                detail = f"{detail}; decoded host: {safety.decoded_domain}"
            warnings.append(f"{tool_name}.{arg_path} URL warning: {detail}")

    return warnings


def _process_hitl_interrupts(state: StreamState, console: Console) -> None:
    """Iterate over pending HITL interrupts and build approval/rejection responses.

    After processing, `state.pending_interrupts` is cleared and decisions
    are written into `state.hitl_response` so the agent can be resumed.

    Args:
        state: Stream state containing the pending interrupts to process.
        console: Rich console for status output.
    """
    current_interrupts = dict(state.pending_interrupts)
    state.pending_interrupts.clear()

    for interrupt_id, hitl_request in current_interrupts.items():
        decisions = [
            _make_hitl_decision(action_request, console)
            for action_request in hitl_request["action_requests"]
        ]
        state.hitl_response[interrupt_id] = {"decisions": decisions}


async def _stream_agent(
    agent: Any,  # noqa: ANN401
    stream_input: dict[str, Any] | Command,
    config: RunnableConfig,
    state: StreamState,
    console: Console,
    file_op_tracker: FileOpTracker,
) -> None:
    """Consume the full agent stream and update *state* with results.

    Args:
        agent: The agent (Pregel or RemoteAgent).
        stream_input: Either the initial user message dict or a
            `Command(resume=...)` for HITL continuation.
        config: LangGraph runnable config (thread ID, metadata, etc.).
        state: Shared stream state.
        console: Rich console for formatted output.
        file_op_tracker: Tracker for file-operation diffs.

    Raises:
        TimeoutError: When ``BOG_AGENTS_STREAM_CHUNK_TIMEOUT_SECONDS`` is
            set to a positive value and that many seconds elapse between
            chunks. Disabled by default — set the env var to re-impose a
            hard per-chunk cap (e.g. for tightly-bounded CI jobs).
    """
    # H2: a hung remote streaming call would pin CI pipelines
    # indefinitely. Cap the *gap between chunks* (rather than total
    # turn time) so legitimate long runs proceed but a stalled stream
    # gets cancelled and reported. Override via
    # ``BOG_AGENTS_STREAM_CHUNK_TIMEOUT_SECONDS=N`` (or =0 / none for
    # no cap).
    import asyncio

    chunk_timeout = _resolve_stream_chunk_timeout()
    # Announce the chunk-timeout policy on every stream start. Without
    # this, an operator hitting a stalled-and-cancelled stream had no
    # way to correlate the eventual TimeoutError back to which knob
    # was in play (default? env override? off entirely?). The log
    # cost is trivial and the on-call signal is real.
    if chunk_timeout is None:
        logger.info(
            "agent stream: per-chunk timeout disabled (BOG_AGENTS_STREAM_CHUNK_TIMEOUT_SECONDS=0)"
        )
    else:
        logger.info(
            "agent stream: per-chunk timeout %.0fs (override via BOG_AGENTS_STREAM_CHUNK_TIMEOUT_SECONDS)",
            chunk_timeout,
        )
    stream_iter = agent.astream(
        stream_input,
        stream_mode=["messages", "updates"],
        subgraphs=True,
        config=config,
        durability="exit",
    )
    iterator = aiter(stream_iter)
    last_chunk_at = time.monotonic()
    while True:
        try:
            if chunk_timeout is None:
                chunk = await anext(iterator)
            else:
                chunk = await asyncio.wait_for(anext(iterator), timeout=chunk_timeout)
        except StopAsyncIteration:
            break
        except TimeoutError as exc:
            elapsed = time.monotonic() - last_chunk_at
            msg = (
                f"Agent stream stalled — no chunk received in "
                f"{elapsed:.0f}s (timeout {chunk_timeout:.0f}s). "
                f"The remote may be unreachable or the model may be "
                f"hung. Set BOG_AGENTS_STREAM_CHUNK_TIMEOUT_SECONDS=0 "
                f"to disable, or to a larger value for slower paths."
            )
            logger.warning(msg)
            raise TimeoutError(msg) from exc
        last_chunk_at = time.monotonic()
        _process_stream_chunk(chunk, state, console, file_op_tracker)


def _stats_payload(stats: SessionStats, wall_time: float) -> dict[str, Any]:
    """The `stats` object of the `--json` envelope and the `--jsonl` final event.

    `input_tokens` counts every prompt token; `cache_read_tokens` and
    `cache_write_tokens` say how many of them were cached. `cost_usd` is the
    run's list-price cost with those priced at their own rates (`0.0` for a
    model without a price, such as a local one).
    """
    from bog_agents_cli.cost_controller import turn_cost_usd

    per_model = stats.per_model.values()
    return {
        "wall_time_seconds": round(wall_time, 3),
        "model": next(iter(stats.per_model), None),
        "request_count": stats.request_count,
        "input_tokens": stats.input_tokens,
        "output_tokens": stats.output_tokens,
        "cache_read_tokens": sum(m.cache_read_tokens for m in per_model),
        "cache_write_tokens": sum(m.cache_write_tokens for m in per_model),
        "cost_usd": round(turn_cost_usd(stats), 6),
    }


def _daily_ceiling_refusal(console: Console, *, quiet: bool) -> bool:
    """Apply the daily spend ceiling to a headless run.

    The ceiling (`cost.daily_ceiling_usd`) is one cap for the user, whichever
    surface spends: the TUI checks it before every turn, and a `-p` / `-n` run
    is one turn. A failure to read the caps or the ledger never blocks a run.

    Args:
        console: Console for the refusal or the approaching-the-ceiling note.
        quiet: Suppress the note (a refusal is always printed).

    Returns:
        `True` when today's spend has reached the ceiling and the run must not start.
    """
    try:
        from bog_agents_cli.cost_controller import daily_gate

        blocked, note = daily_gate(cwd=Path.cwd())
    except Exception:
        logger.debug("cost: daily gate failed; run allowed", exc_info=True)
        return False
    if note and (blocked or not quiet):
        console.print(Text(note, style="bold red" if blocked else "yellow"))
    return blocked


def _record_run_spend(stats: SessionStats) -> None:
    """Add a headless run's spend to the durable ledger, as the TUI does per turn."""
    try:
        from bog_agents_cli.cost_controller import record_turn_spend

        record_turn_spend(stats, cwd=Path.cwd())
    except Exception:
        logger.debug("cost: could not record the run's spend", exc_info=True)


async def _run_agent_loop(
    agent: Any,  # noqa: ANN401
    message: str,
    config: RunnableConfig,
    console: Console,
    file_op_tracker: FileOpTracker,
    *,
    quiet: bool = False,
    stream: bool = True,
    thread_url_lookup: ThreadUrlLookupState | None = None,
    output_format: str = "text",
) -> StreamState:
    """Run the agent and handle HITL interrupts until the task completes.

    The loop processes at most `_MAX_HITL_ITERATIONS` rounds to prevent
    runaway retries (e.g. the agent repeatedly attempting rejected commands).

    Args:
        agent: The agent (Pregel or RemoteAgent).
        message: The user's task message.
        config: LangGraph runnable config.
        console: Rich console for formatted output.
        file_op_tracker: Tracker for file-operation diffs.
        quiet: Suppress diagnostic formatting on stdout.
        stream: When `True`, text is written to stdout as it arrives.

            When `False`, the full response is buffered and flushed at
            the end.
        thread_url_lookup: Optional non-blocking lookup state for rendering
            a fast-follow LangSmith thread link.
        output_format: Output format selector — `"text"` for streamed
            human output, `"json"` for a buffered envelope flushed at
            end of run.

    Raises:
        HITLIterationLimitError: If the HITL iteration limit is exceeded.
    """
    state = StreamState(quiet=quiet, stream=stream, output_format=output_format)
    stream_input: dict[str, Any] | Command = {
        "messages": [{"role": "user", "content": message}]
    }

    thread_id = config.get("configurable", {}).get("thread_id", "")
    if output_format == "jsonl":
        _emit_jsonl({"type": "start", "thread_id": thread_id})
    await dispatch_hook("session.start", {"thread_id": thread_id})

    start_time = time.monotonic()

    try:
        # Initial stream
        await _stream_agent(
            agent, stream_input, config, state, console, file_op_tracker
        )

        # Handle HITL interrupts
        iterations = 0
        while state.interrupt_occurred:
            iterations += 1
            if iterations > _MAX_HITL_ITERATIONS:
                msg = (
                    f"Exceeded {_MAX_HITL_ITERATIONS} HITL interrupt rounds. "
                    "The agent may be stuck retrying rejected commands."
                )
                raise HITLIterationLimitError(msg)
            state.interrupt_occurred = False
            state.hitl_response.clear()
            _process_hitl_interrupts(state, console)
            # Merge in any fail-closed rejects staged for malformed interrupts.
            # These are held out of `hitl_response` (which was just cleared) so
            # they survive to here; deliver them exactly once, then clear so a
            # subsequent resume round doesn't re-send a stale reject.
            state.hitl_response.update(state.malformed_rejects)
            state.malformed_rejects.clear()
            stream_input = Command(resume=state.hitl_response)
            await _stream_agent(
                agent, stream_input, config, state, console, file_op_tracker
            )
    finally:
        # A run that fails or is interrupted has still spent what it spent.
        _record_run_spend(state.stats)

    wall_time = time.monotonic() - start_time
    _flush_pending_tool_calls(state)

    if output_format == "json":
        # JSON envelope replaces the streamed text response. Stream chunks
        # were already written to stdout, but for --json users want a
        # single machine-readable envelope. We discard partial text in
        # favour of the assembled final response and stats.
        import json as _json

        envelope = {
            "schema_version": 1,
            "command": "run",
            "data": {
                "thread_id": thread_id,
                "response": "".join(state.full_response).strip(),
                "tool_calls": state.tool_calls,
                "stats": _stats_payload(state.stats, wall_time),
            },
        }
        _write_text(_json.dumps(envelope) + "\n")
    elif output_format == "jsonl":
        # Per-event lines already streamed; emit a terminal `final` event with
        # the assembled response, tool calls, and stats for consumers that want
        # a single summary record at the end of the stream.
        _emit_jsonl(
            {
                "type": "final",
                "thread_id": thread_id,
                "response": "".join(state.full_response).strip(),
                "tool_calls": state.tool_calls,
                "stats": _stats_payload(state.stats, wall_time),
            }
        )
    elif state.full_response:
        if not state.stream:
            _write_text("".join(state.full_response))
        _write_newline()

    if not quiet and output_format not in ("json", "jsonl"):
        console.print()
        if (
            thread_url_lookup is not None
            and thread_url_lookup.done.is_set()
            and thread_url_lookup.url
        ):
            link_text = Text("View in LangSmith: ", style="dim")
            link_text.append(
                thread_url_lookup.url,
                style=Style(dim=True, link=thread_url_lookup.url),
            )
            console.print(link_text)
        console.print("[green]✓ Task completed[/green]")
        print_usage_table(state.stats, wall_time, console)

    await dispatch_hook("task.complete", {"thread_id": thread_id})
    await dispatch_hook("session.end", {"thread_id": thread_id})

    return state


def _build_non_interactive_header(
    assistant_id: str,
    thread_id: str,
    *,
    include_thread_link: bool = False,
) -> Text:
    """Build the non-interactive mode header with model, agent, and thread info.

    By default, this function avoids LangSmith network lookups and renders the
    thread ID as plain text. Callers can opt in to hyperlink resolution.

    Args:
        assistant_id: Agent identifier.
        thread_id: Thread identifier.
        include_thread_link: Whether to resolve and render a LangSmith link for
            the thread ID.

    Returns:
        Rich Text object with the formatted header line.
    """
    default_label = " (default)" if assistant_id == DEFAULT_AGENT_NAME else ""
    parts: list[tuple[str, str | Style]] = [
        (f"Agent: {assistant_id}{default_label}", "dim"),
    ]

    if settings.model_name:
        parts.extend([(" | ", "dim"), (f"Model: {settings.model_name}", "dim")])

    parts.append((" | ", "dim"))

    thread_url = build_langsmith_thread_url(thread_id) if include_thread_link else None
    if thread_url:
        parts.extend(
            [
                ("Thread: ", "dim"),
                (thread_id, Style(dim=True, link=thread_url)),
            ]
        )
    else:
        parts.append((f"Thread: {thread_id}", "dim"))

    return Text.assemble(*parts)


async def run_non_interactive(
    message: str,
    assistant_id: str = "agent",
    model_name: str | None = None,
    model_params: dict[str, Any] | None = None,
    sandbox_type: str = "none",  # str (not None) to match argparse choices
    sandbox_id: str | None = None,
    sandbox_setup: str | None = None,
    *,
    profile_override: dict[str, Any] | None = None,
    quiet: bool = False,
    stream: bool = True,
    mcp_config_path: str | None = None,
    no_mcp: bool = False,
    trust_project_mcp: bool = False,
    output_format: str = "text",
    auto_commit: bool = False,
    resume_thread_id: str | None = None,
    auto_approve: bool = False,
    always_ask: bool = False,
    auto_mode: bool = False,
    plan_mode: bool = False,
    plan_only: bool = False,
    sink: list[str] | None = None,
    mini: bool = False,
    restricted: bool = False,
) -> int:
    """Run a single task non-interactively and exit.

    The agent is created with `interactive=False`, which tailors the system
    prompt for autonomous headless execution (no clarification questions,
    reasonable assumptions).

    Shell access and auto-approval are controlled by `--shell-allow-list`:

    - Not set → shell disabled, all other tools auto-approved.
    - `recommended` or explicit list → shell enabled, commands gated by
        allow-list; non-shell tools approved unconditionally.
    - `all` → shell enabled, any command allowed, all tools auto-approved.

    Note: startup header rendering avoids synchronous LangSmith URL lookups.
    A background thread resolves the thread URL concurrently and the result is
    displayed after task completion if available.

    Args:
        message: The task/message to execute.
        assistant_id: Agent identifier for memory storage.
        model_name: Optional model name to use.
        model_params: Extra kwargs from `--model-params` to pass to the model.

            These override config file values.
        sandbox_type: Type of sandbox (`'none'`, `'modal'`,
            `'runloop'`, `'daytona'`, `'langsmith'`).
        sandbox_id: Optional existing sandbox ID to reuse.
        sandbox_setup: Optional path to setup script to run in the sandbox
            after creation.
        profile_override: Extra profile fields from `--profile-override`.

            Merged on top of config file profile overrides.
        quiet: When `True`, all console output (headers, status messages,
            tool notifications, HITL decisions, errors) is redirected to
            stderr so that only the agent's response text appears on stdout.
        stream: When `True` (default), text chunks are written to stdout
            as they arrive.

            When `False`, the full response is buffered and written to stdout in
            one shot after the agent finishes.
        mcp_config_path: Optional path to MCP servers JSON configuration file.
            Merged on top of auto-discovered configs (highest precedence).
        no_mcp: Disable all MCP tool loading.
        trust_project_mcp: When `True`, allow project-level stdio MCP
            servers. When `False` (default), project stdio servers are
            silently skipped.
        output_format: Output format — `"text"` (default, human-readable
            stream) or `"json"` (single-line envelope on stdout, all
            chrome routed to stderr).
        auto_commit: When `True`, run `run_auto_commit()` after the agent
            loop completes successfully so file changes land in a
            conventional commit tagged `(bog-agent)`. No-op outside a
            git repo or when there are no changes.
        resume_thread_id: When set, resume the named LangGraph thread
            instead of allocating a fresh one — exposes `-r THREAD_ID`
            to non-interactive mode.
        auto_approve: When `True` (typically because the caller passed
            `--auto-approve`), opt the headless run into full
            autonomy: shell access is enabled and HITL gating is
            bypassed, so the agent can run typecheck/tests/etc.
            without a human approving each command. Without this,
            `-n` mode silently runs without shell tools (Fix #36).
        always_ask: Reject the run with exit code 2 when `True`. The
            paranoid always-ask mode requires a human to approve every
            tool call, which is impossible in non-interactive mode; we
            refuse the combination loudly rather than hanging.
        auto_mode: Smart auto-approval (acceptEdits). When `True` and no
            explicit shell allow-list is set, the curated recommended
            safe-command list is applied so edits auto-approve while risky
            shell still requires an allow-list. Maps from `--auto` /
            `--permission-mode acceptEdits`.
        plan_mode: When `True` (from `--permission-mode plan`), refuse the
            run with exit code 2 — plan-mode tool stripping is interactive
            only and would not be enforced headless.

        plan_only: ROADMAP #69: build the agent with the plan-mode mutating tools
            never registered (the headless `--plan` planning pass).
        sink: When given, the agent's final text is appended to it (the planning
            pass hands its plan to the execution pass this way).
        mini: Build the agent on the SDK's `lean` harness profile (`--mini`).
        restricted: Run under the `--restricted` trust profile (ROADMAP #48).
            Auto-approval and auto mode are forced off, exactly as the
            interactive path does, and the agent is built without the
            process-spawning tool set.

    Returns:
        Exit code: 0 for success, 1 for error, 130 for keyboard interrupt.
    """
    if restricted:
        # ROADMAP #48: a restricted run never starts in bypass / accept-edits.
        auto_approve = False
        auto_mode = False

    # stderr=True routes all console.print() to stderr; agent response text
    # uses _write_text() -> sys.stdout directly. Both --quiet and --json
    # need stdout reserved for the actual payload — chrome (server-ready,
    # thread headers, status line) must land on stderr.
    console = (
        Console(stderr=True)
        if (quiet or output_format in ("json", "jsonl"))
        else Console()
    )

    # J2 fix: bail on always_ask BEFORE we instantiate any models.
    # The combination is logically incompatible (non-interactive has no
    # human to approve tool calls), so building a model first would be
    # both wasteful and — for providers like Bedrock — failure-prone
    # when the optional SDK isn't installed in the runtime that's
    # asking for an early-exit return code.
    if always_ask:
        if not quiet:
            console.print(
                Text(
                    "--always-ask requires an interactive TTY; refusing to run "
                    "non-interactive task that would block waiting for approval.",
                    style="bold red",
                )
            )
        return 2

    # Plan mode strips mutating tools at the model level, which is only wired
    # for the interactive TUI. Headless non-shell tools auto-approve, so
    # running "plan" here without enforcement would let the agent write files
    # despite the read-only contract. Refuse rather than silently violate it.
    if plan_mode:
        if not quiet:
            console.print(
                Text(
                    "--permission-mode plan is interactive-only; run the TUI "
                    "for read-only planning, or use 'default'/'acceptEdits' "
                    "non-interactively.",
                    style="bold red",
                )
            )
        return 2

    # acceptEdits (--auto / --permission-mode acceptEdits) headless: edits and
    # other non-shell tools already auto-approve; gate shell with the curated
    # recommended allow-list so risky commands still require an explicit list
    # rather than silently running. Honour an explicit --shell-allow-list if
    # the user already set one. (Fixes the previously-dropped headless --auto.)
    if auto_mode and not auto_approve and not settings.shell_allow_list:
        from bog_agents_cli.config import parse_shell_allow_list

        settings.shell_allow_list = parse_shell_allow_list("recommended")
        if not quiet:
            console.print(
                Text(
                    "Auto mode (acceptEdits): edits auto-approved; shell gated "
                    "by the recommended safe-command list.",
                    style="dim",
                )
            )

    if _daily_ceiling_refusal(console, quiet=quiet):
        return 2

    try:
        result = create_model(
            model_name,
            extra_kwargs=model_params,
            profile_overrides=profile_override,
        )
    except ModelConfigError as e:
        console.print(f"[bold red]Error:[/bold red] {e}")
        return 1

    result.apply_to_settings()
    if not quiet:
        # Say so when the harness shrinks itself to fit a small context window.
        from bog_agents_cli.local_runtime import plan_fit

        fit_plan = plan_fit(
            result.context_limit, requested_profile="lean" if mini else None
        )
        for note in fit_plan.notes:
            console.print(Text(note, style="dim"))
    # If the caller passed -r THREAD_ID, resume that thread so its history
    # is loaded into the LangGraph checkpointer; otherwise allocate fresh.
    thread_id = resume_thread_id or generate_thread_id()

    try:
        cwd = str(Path.cwd())
    except OSError:
        logger.warning("Could not determine working directory", exc_info=True)
        cwd = ""
    metadata: dict[str, str] = {
        "assistant_id": assistant_id,
        "agent_name": assistant_id,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    if cwd:
        metadata["cwd"] = cwd
    from bog_agents_cli.git_branch import _get_git_branch

    branch = _get_git_branch()
    if branch:
        metadata["git_branch"] = branch

    config: RunnableConfig = {
        "configurable": {"thread_id": thread_id},
        "metadata": metadata,
    }

    thread_url_lookup: ThreadUrlLookupState | None = None
    if not quiet:
        thread_url_lookup = _start_langsmith_thread_url_lookup(thread_id)
        console.print(Text("Running task non-interactively...", style="dim"))
        header = _build_non_interactive_header(assistant_id, thread_id)
        console.print(header)

    import asyncio
    import contextlib

    from bog_agents_cli.local_session import in_process_enabled, local_session
    from bog_agents_cli.server_manager import server_session

    # A one-shot run needs no server: build the graph here unless the user
    # switched `headless.in_process` off.
    in_process = in_process_enabled()

    # Launch MCP preload concurrently with server startup. In-process, the
    # agent build loads MCP itself, so a second discovery would only cost time.
    mcp_task: asyncio.Task[Any] | None = None
    if not no_mcp and not quiet and not in_process:
        try:
            from bog_agents_cli.main import _preload_session_mcp_server_info

            mcp_task = asyncio.create_task(
                _preload_session_mcp_server_info(
                    mcp_config_path=mcp_config_path,
                    no_mcp=no_mcp,
                    trust_project_mcp=trust_project_mcp,
                )
            )
        except Exception:
            # H9: if task *creation* failed (rare — usually an import
            # error in _preload_session_mcp_server_info), make sure we
            # don't end up awaiting an undefined/None task below. The
            # local was already initialised to ``None`` at line 1105,
            # but we reset explicitly here so the intent is obvious.
            mcp_task = None
            logger.warning("MCP metadata preload task creation failed", exc_info=True)

    # ``always_ask`` is now rejected up-front (before create_model),
    # so by the time we reach this point it's guaranteed False. The
    # late-check branch used to also cancel a half-built MCP preload
    # task; that's no longer reachable, so we drop it for clarity.

    try:
        # When the caller passes --auto-approve they're opting into headless
        # autonomy — the agent should have shell access to run tsc/vitest/
        # npm/etc. Otherwise shell is gated by --shell-allow-list (Fix #36).
        # Without this, --auto-approve was silently dropped in -n mode and
        # the agent kept emitting "Please run X in your terminal" because
        # it had no execute tool to call (recurring #18 symptom).
        enable_shell = (
            auto_approve or bool(settings.shell_allow_list)
        ) and not plan_only
        shell_is_unrestricted = auto_approve or isinstance(
            settings.shell_allow_list, type(SHELL_ALLOW_ALL)
        )
        use_auto_approve = auto_approve or (not enable_shell) or shell_is_unrestricted

        if not quiet:
            console.print(
                Text(
                    "Building agent..."
                    if in_process
                    else "Starting LangGraph server...",
                    style="dim",
                )
            )

        from contextlib import AsyncExitStack

        async with AsyncExitStack() as stack:
            # Bound only server startup, not the agent loop body. 45 s
            # comfortably covers langgraph subprocess boot + first client
            # handshake on a slow host; longer means the server is stuck
            # (port collision, missing deps, infinite import loop) and we'd
            # rather fail loudly than hang the CLI forever.
            if in_process:
                session_cm = local_session(
                    model=result.model,
                    assistant_id=assistant_id,
                    auto_approve=use_auto_approve,
                    sandbox_type=sandbox_type,
                    sandbox_id=sandbox_id,
                    sandbox_setup=sandbox_setup,
                    enable_shell=enable_shell,
                    mcp_config_path=mcp_config_path,
                    no_mcp=no_mcp,
                    trust_project_mcp=trust_project_mcp,
                    interactive=False,
                    plan_only=plan_only,
                    harness_profile="lean" if mini else None,
                    restricted=restricted,
                )
            else:
                session_cm = server_session(
                    assistant_id=assistant_id,
                    model_name=model_name,
                    model_params=model_params,
                    auto_approve=use_auto_approve,
                    sandbox_type=sandbox_type,
                    sandbox_id=sandbox_id,
                    sandbox_setup=sandbox_setup,
                    enable_shell=enable_shell,
                    enable_ask_user=False,
                    mcp_config_path=mcp_config_path,
                    no_mcp=no_mcp,
                    trust_project_mcp=trust_project_mcp,
                    interactive=False,
                    plan_only=plan_only,
                    harness_profile="lean" if mini else None,
                    restricted=restricted,
                )
            try:
                async with asyncio.timeout(45):
                    agent, _server_proc = await stack.enter_async_context(session_cm)
            except FileNotFoundError as exc:
                console.print(
                    f"[bold red]Error:[/bold red] MCP config file not found: {exc}"
                )
                return 1
            except TimeoutError:
                if in_process:
                    console.print(
                        "\n[red]The agent could not be built within 45 s.[/red]\n"
                        "[yellow]An MCP server or sandbox is probably not responding. "
                        "Retry with `--no-mcp`, or run `bog-agents --doctor`.[/yellow]"
                    )
                    return 1
                console.print(
                    "\n[red]LangGraph server failed to start within 45 s.[/red]\n"
                    "[yellow]Possible causes: port already in use, missing "
                    "dependencies, or a broken provider config. Run "
                    "`bog-agents --doctor` to investigate.[/yellow]"
                )
                return 1

            # Collect MCP preload result (ran concurrently with server startup)
            if mcp_task is not None:
                try:
                    mcp_info = await mcp_task
                    if mcp_info:
                        tool_count = sum(len(s.tools) for s in mcp_info)
                        if tool_count:
                            label = "MCP tool" if tool_count == 1 else "MCP tools"
                            console.print(
                                f"[green]✓ Loaded {tool_count} {label}[/green]"
                            )
                except Exception:
                    logger.warning("MCP metadata preload failed", exc_info=True)

            if not quiet:
                console.print(
                    "[green]✓ Agent ready[/green]"
                    if in_process
                    else "[green]✓ Server ready[/green]"
                )

            file_op_tracker = FileOpTracker(assistant_id=assistant_id, backend=None)

            # JSON output: suppress mid-stream stdout writes so only the
            # envelope reaches stdout. Diagnostic chrome is already routed
            # via stderr console.
            effective_stream = (
                stream and output_format != "json"
            )  # jsonl streams per-event lines
            # Snapshot the working tree just before the agent runs so we
            # can diff against it after to compute the exact set of
            # files the run created or modified. This is the bulletproof
            # fallback when stream-introspection misses tool calls hidden
            # inside subagent / langgraph-dev namespaces.
            pre_run_dirty = await _git_dirty_paths(Path.cwd()) if auto_commit else set()

            final_state = await _run_agent_loop(
                agent,
                message,
                config,
                console,
                file_op_tracker,
                quiet=quiet or output_format in ("json", "jsonl"),
                stream=effective_stream,
                thread_url_lookup=thread_url_lookup,
                output_format=output_format,
            )
            if (
                sink is not None
            ):  # ROADMAP #69: the planning pass hands its text to the executor
                sink.append("".join(final_state.full_response))

            if auto_commit:
                from bog_agents_cli.auto_commit import run_auto_commit

                # Scope auto-commit to files the agent actually touched
                # (Fix #25). Two sources of truth, unioned:
                #   1. StreamState.edited_paths captured from tool_call
                #      args while the stream ran (best when the path
                #      shows up).
                #   2. `git status --porcelain` diff between pre-run and
                #      post-run — catches everything that ended up in
                #      the working tree, regardless of which subgraph
                #      issued the write. Critical because langgraph-dev
                #      sub-graph messages don't always carry their
                #      args back to the CLI process.
                stream_paths = set(final_state.edited_paths)
                post_run_dirty = await _git_dirty_paths(Path.cwd())
                fresh_dirty = post_run_dirty - pre_run_dirty
                edited_paths = sorted(stream_paths | fresh_dirty)

                sha = await run_auto_commit(
                    cwd=Path.cwd(),
                    paths=edited_paths or None,
                )
                if sha and not quiet and output_format != "json":
                    if edited_paths:
                        console.print(
                            f"[dim]auto-commit: created {sha} ({len(edited_paths)} file(s))[/dim]"
                        )
                    else:
                        console.print(f"[dim]auto-commit: created {sha}[/dim]")

    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted[/yellow]")
        return 130
    except HITLIterationLimitError as e:
        console.print(f"\n[red]{e}[/red]")
        console.print(
            "[yellow]Hint: The agent may be repeatedly attempting commands "
            "that are not in the allow-list. Consider expanding the "
            "--shell-allow-list or adjusting the task.[/yellow]"
        )
        return 1
    except (ValueError, OSError) as e:
        logger.exception("Error during non-interactive execution")
        console.print(f"\n[red]Error: {e}[/red]")
        return 1
    except Exception as e:
        logger.exception("Unexpected error during non-interactive execution")
        # langgraph forwards server-side exceptions as `RemoteException` with a
        # generic 'An internal error occurred' message — the original detail is
        # lost over SSE. When running on Ollama, the most likely cause is a
        # model that does not support tool calls.
        err_str = str(e).lower()
        err_name = type(e).__name__
        spec_lower = (model_name or "").lower()
        is_remote = err_name == "RemoteException"
        is_tool_capability_error = (
            is_remote
            and "'responseerror'" in err_str
            and "internal error" in err_str
            and spec_lower.startswith("ollama:")
        )
        is_bedrock_model = spec_lower.startswith(("bedrock:", "bedrock_converse:"))
        is_bedrock_auth_error = is_bedrock_model and (
            "tokenretrievalerror" in err_str
            or "nocredentialserror" in err_str
            or "expired" in err_str
            or "sso" in err_str
            or (is_remote and "internal error" in err_str)
        )
        is_connection_error = (
            err_name
            in (
                "ConnectError",
                "ConnectTimeout",
                "ReadTimeout",
                "ConnectionRefusedError",
                "ClientConnectorError",
            )
            or "connection refused" in err_str
            or "connection reset" in err_str
            or "name or service not known" in err_str
            or "failed to establish a new connection" in err_str
        )
        is_model_not_found = (
            "not_found_error" in err_str
            or "model_not_found" in err_str
            or err_name == "NotFoundError"
            or (is_remote and "model" in err_str and "not found" in err_str)
        )
        is_rate_limit = (
            err_name == "RateLimitError"
            or "rate_limit" in err_str
            or "rate limit" in err_str
            or "429" in err_str
        )
        is_auth_error = (
            err_name in ("AuthenticationError", "PermissionDeniedError")
            or "invalid api key" in err_str
            or "incorrect api key" in err_str
            or "unauthorized" in err_str
            or "authentication" in err_str
        )

        if is_tool_capability_error:
            console.print(f"\n[red]Unexpected error ({err_name}): {e}[/red]")
            console.print(
                "[yellow]The selected Ollama model likely does not support tool calls. "
                "Try a tool-capable model such as `qwen3-coder-next:latest` or `gpt-oss:20b`, "
                "or run `bog-agents --doctor` to confirm Ollama is reachable.[/yellow]"
            )
        elif is_bedrock_auth_error:
            console.print(f"\n[red]Unexpected error ({err_name}): {e}[/red]")
            console.print(
                "[yellow]This looks like an AWS Bedrock credential issue. Try:\n"
                "  - `aws sso login` to refresh an expired SSO session\n"
                "  - `aws configure` if no credentials are set\n"
                "  - `bog-agents --doctor` to verify the credential probe[/yellow]"
            )
        elif is_connection_error:
            console.print(f"\n[red]Connection error ({err_name}): {e}[/red]")
            console.print(
                "[yellow]Could not reach the model provider. Check your network "
                "connection, proxy settings, and (for local providers like Ollama) "
                "that the service is running. `bog-agents --doctor` can help.[/yellow]"
            )
        elif is_model_not_found:
            console.print(f"\n[red]Model not found ({err_name}): {e}[/red]")
            console.print(
                f"[yellow]The model {model_name!r} was not recognized by the "
                "provider. Verify the model id against the provider's catalog, "
                "or browse models with the `/model` selector in the interactive "
                "TUI.[/yellow]"
            )
        elif is_auth_error:
            console.print(f"\n[red]Authentication error ({err_name}): {e}[/red]")
            console.print(
                "[yellow]The provider rejected your credentials. Check the relevant "
                "environment variable (e.g. ANTHROPIC_API_KEY, OPENAI_API_KEY) and "
                "run `bog-agents --doctor` to confirm.[/yellow]"
            )
        elif is_rate_limit:
            console.print(f"\n[red]Rate limited ({err_name}): {e}[/red]")
            console.print(
                "[yellow]The provider is rate-limiting requests. Wait a minute "
                "and retry, or switch to a different model/provider.[/yellow]"
            )
        else:
            console.print(f"\n[red]Unexpected error ({err_name}): {e}[/red]")
        return 1
    else:
        return 0
    finally:
        # S37: the MCP preload task is created before this try block and is
        # only awaited on the happy path (after the server session is
        # entered). Every early return — the 45 s server-start timeout and
        # all the except handlers above — would otherwise leave the task
        # detached, where it can spawn MCP stdio subprocesses that outlive
        # the call. Cancel-and-drain it here so no coroutine leaks on any
        # exit path.
        if mcp_task is not None and not mcp_task.done():
            mcp_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await mcp_task


PLANNING_PREFIX = (
    "Plan only - do not make changes. Produce a numbered, step-by-step plan for this task: for each step "
    "name the files it touches and how it will be verified. Reply with the plan and nothing else.\n\n"
)
_PHASE_KWARGS = {
    "auto_approve",
    "auto_mode",
    "always_ask",
    "plan_mode",
    "plan_only",
    "sink",
    "stream",
}


async def run_plan_then_execute(
    message: str,
    *,
    execute: bool,
    quiet: bool = False,
    auto_approve: bool = False,
    **kwargs: Any,
) -> int:
    """`--plan`: a read-only planning pass, then (with `--auto` / `--auto-approve`) an execution pass on the brief (ROADMAP #69).

    The planning agent is built `plan_only` (no write / edit / execute / git
    mutation tools exist for it), so it cannot act; its plan is printed, then
    turned into an execution brief by `plan_review.PlanReview` and run as a
    normal `--auto` (acceptEdits) or `--auto-approve` task.
    """
    from bog_agents_cli.plan_review import PlanReview

    passthrough = {k: v for k, v in kwargs.items() if k not in _PHASE_KWARGS}
    captured: list[str] = []
    code = await run_non_interactive(
        PLANNING_PREFIX + message,
        quiet=quiet,
        stream=False,
        plan_only=True,
        auto_approve=True,
        sink=captured,
        **passthrough,
    )
    plan = captured[0].strip() if captured else ""
    if code != 0 or not plan:
        return code or 1
    if not execute:
        if not quiet:
            sys.stderr.write(
                "\nPlan ready. Re-run with --auto (or --auto-approve) to execute it.\n"
            )
        return 0
    brief = PlanReview.from_text(plan, title="Plan").execution_brief()
    if not quiet:
        sys.stderr.write("\nExecuting the plan...\n")
    return await run_non_interactive(
        brief,
        quiet=quiet,
        auto_mode=not auto_approve,
        auto_approve=auto_approve,
        **passthrough,
    )
