"""Accept the argument names models actually send to the file tools.

`ls`, `glob` and `grep` take `path`; `read_file`, `write_file`, `edit_file`
and `delete` take `file_path`. Models generalise from the first group: in 31
recorded runs of one task on a local model, `read_file(path=...)` was sent in
8, each time earning a "file_path: Field required" error and another turn.

The rewrite happens on the model's response, before the call is stored, so
approval prompts, hooks, logs and the tool itself all see the canonical names.
The schema the model is shown does not change. An alias is used only when the
canonical argument is absent, which means only for a call that would otherwise
be rejected: no working call changes meaning.

This is the argument-name sibling of `tools/coercion.py`, which does the same
for loose argument *values*.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from langchain_core.messages import AIMessage

_FILE_PATH = ("path", "filepath", "filename", "file")

_RENAMES: dict[str, dict[str, tuple[str, ...]]] = {
    "read_file": {"file_path": _FILE_PATH},
    "write_file": {"file_path": _FILE_PATH},
    "edit_file": {"file_path": _FILE_PATH, "old_string": ("old_str",), "new_string": ("new_str",)},
    "delete": {"file_path": _FILE_PATH},
}
"""Tool name -> canonical argument -> the other names it is accepted under, in order of preference."""

_LINE_START = ("line_start", "start_line")
_LINE_END = ("line_end", "end_line")


def _as_line_number(value: object) -> int | None:
    """A line number sent as an int or a digit string; anything else is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _line_range(args: dict[str, Any]) -> dict[str, Any] | None:
    """Rewrite a 1-indexed inclusive line range as `read_file`'s `offset` / `limit`.

    Only when the call names neither `offset` nor `limit`: a call that mixes
    the two vocabularies is left as it is.
    """
    if "offset" in args or "limit" in args:
        return None
    start_key = next((key for key in _LINE_START if key in args), None)
    end_key = next((key for key in _LINE_END if key in args), None)
    if start_key is None and end_key is None:
        return None
    start = _as_line_number(args[start_key]) if start_key else 1
    end = _as_line_number(args[end_key]) if end_key else None
    if start is None or (end_key and end is None):
        return None
    start = max(start, 1)
    rewritten = {key: value for key, value in args.items() if key not in (start_key, end_key)}
    if start_key:
        rewritten["offset"] = start - 1
    if end is not None and end >= start:
        rewritten["limit"] = end - start + 1
    return rewritten


def canonical_args(tool_name: str, args: object) -> dict[str, Any] | None:
    """Rewrite a tool call's arguments to the names the tool declares.

    Args:
        tool_name: The tool being called.
        args: The arguments as the model sent them.

    Returns:
        The rewritten arguments, or `None` when nothing needed to change.
    """
    if not isinstance(args, dict):
        return None
    current: dict[str, Any] = args
    for canonical, aliases in _RENAMES.get(tool_name, {}).items():
        if canonical in current:
            continue
        alias = next((name for name in aliases if name in current), None)
        if alias is not None:
            current = {(canonical if key == alias else key): value for key, value in current.items()}
    if tool_name == "read_file":
        current = _line_range(current) or current
    return None if current is args else current


def canonicalize_message(message: AIMessage) -> AIMessage:
    """Return `message` with every tool call's arguments under their canonical names."""
    if not message.tool_calls:
        return message
    changed = False
    calls = []
    for call in message.tool_calls:
        rewritten = canonical_args(call["name"], call.get("args"))
        if rewritten is None:
            calls.append(call)
        else:
            calls.append({**call, "args": rewritten})
            changed = True
    return message.model_copy(update={"tool_calls": calls}) if changed else message


def canonicalize_response(response: Any) -> Any:  # noqa: ANN401 - whatever shape the handler returned
    """Apply `canonicalize_message` to a model-call result of any of the shapes a handler returns.

    Args:
        response: An `AIMessage`, a `ModelResponse`, or an `ExtendedModelResponse`.

    Returns:
        The same object when nothing changed, otherwise a copy with the
            assistant message's tool-call arguments rewritten.
    """
    if isinstance(response, AIMessage):
        return canonicalize_message(response)
    inner = getattr(response, "model_response", None)
    if inner is not None and dataclasses.is_dataclass(response):
        rewritten = canonicalize_response(inner)
        return response if rewritten is inner else dataclasses.replace(response, model_response=rewritten)
    result = getattr(response, "result", None)
    if isinstance(result, list) and dataclasses.is_dataclass(response):
        messages = [canonicalize_message(m) if isinstance(m, AIMessage) else m for m in result]
        if any(new is not old for new, old in zip(messages, result, strict=True)):
            return dataclasses.replace(response, result=messages)
    return response
