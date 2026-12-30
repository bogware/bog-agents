"""Text commands: slash commands implemented entirely by a controller function.

Most informational and config commands do the same three things: echo the
command, run a TUI-free function and show the string it returns. Such a command
needs no method on `BogAgentsApp`: its `SlashCommand.handler_method` names the
function as `<module>:<function>` (relative to `bog_agents_cli`), and the App's
dispatcher binds it here.

The function has the signature `(command: str) -> str`, receives the full
command line (including the leading slash) and runs in a worker thread, so it
may do blocking I/O.
"""

from __future__ import annotations

import asyncio
import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

TEXT_COMMAND_SEPARATOR = ":"
"""Marks a `handler_method` as a `<module>:<function>` text command."""


def is_text_command(handler_ref: str) -> bool:
    """Return whether `handler_ref` names a controller function rather than an App method."""
    return TEXT_COMMAND_SEPARATOR in handler_ref


def resolve_text_command(handler_ref: str) -> Callable[[str], str]:
    """Import and return the function a `<module>:<function>` reference names.

    Args:
        handler_ref: A reference such as `tool_groups:run_tools_command`.

    Returns:
        The controller function.

    Raises:
        ValueError: If the reference is malformed or does not name a callable.
    """
    module_name, _, function_name = handler_ref.partition(TEXT_COMMAND_SEPARATOR)
    if not module_name or not function_name:
        msg = f"Malformed text-command reference: {handler_ref!r}"
        raise ValueError(msg)
    module = importlib.import_module(f"bog_agents_cli.{module_name}")
    function = getattr(module, function_name, None)
    if not callable(function):
        msg = f"Text-command reference {handler_ref!r} does not name a callable"
        raise ValueError(msg)  # noqa: TRY004 - a missing attribute lands here too; the reference is what is wrong
    return function


def find_handler(app_cls: type, handler_ref: str) -> Callable[..., Any] | None:
    """Return what a `handler_method` names: an App method or a text-command function.

    The one lookup every "does this command have a handler" check should use,
    so the two handler forms cannot drift apart in the drift tests.

    Args:
        app_cls: The App class to look App methods up on.
        handler_ref: A method name, or a `<module>:<function>` reference.

    Returns:
        The callable, or `None` when the reference resolves to nothing.
    """
    if not is_text_command(handler_ref):
        return getattr(app_cls, handler_ref, None)
    try:
        return resolve_text_command(handler_ref)
    except (ImportError, ValueError):
        return None


def bind_text_command(app: Any, handler_ref: str) -> Callable[[str], Awaitable[None]]:  # noqa: ANN401 - the App, duck-typed
    """Return an App-style handler that runs a text command and mounts its output.

    Args:
        app: The running App (only `_mount_message` is used).
        handler_ref: The `<module>:<function>` reference to run.

    Returns:
        An `async (command) -> None` handler, the shape every `_handle_*_command` has.
    """

    async def _handler(command: str) -> None:
        from bog_agents_cli.widgets.messages import AppMessage, UserMessage

        function = resolve_text_command(handler_ref)
        await app._mount_message(UserMessage(command))
        await app._mount_message(AppMessage(await asyncio.to_thread(function, command)))

    return _handler
