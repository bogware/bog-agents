"""Opt-in tool groups: the niche tool sets the agent no longer carries by default.

Every tool schema bound to the agent is sent on every model request. The CLI
used to attach twelve tool-only middleware unconditionally: 70 tools the
average coding turn never calls, costing about 5.4K tokens per request and
pushing small local context windows into truncation. They are now *groups*
that a user switches on:

* `[tools] groups = "browser,pr"` in `~/.bog-agents/config.toml`,
* `BOG_AGENTS_TOOL_GROUPS=browser,pr` for one process, or
* `/tools enable browser` (writes the config key).

`all` restores the previous everything-on behaviour. The tool list is fixed
when the agent is built, so a change applies to the next session; keeping it
fixed is also what keeps the provider prompt cache and a local model's KV
cache valid for the whole session.

This module is TUI-free: the agent builder calls `build_group_middleware`,
and `/tools` (interactive and headless) calls `run_tools_command`.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)

OPTION_KEY = "tools.groups"
"""Manifest key holding the comma-separated list of enabled groups."""

ALL_GROUPS = "all"
"""Value that enables every group (the pre-opt-in behaviour)."""

_NO_GROUPS = frozenset({"", "none", "off", "core"})


@dataclass(frozen=True, slots=True)
class ToolGroup:
    """One opt-in set of tools, delivered by a single tool-only SDK middleware.

    Attributes:
        name: The name users type (`/tools enable <name>`).
        summary: One line shown by `/tools`.
        module: Dotted module that defines the middleware.
        class_name: The middleware class inside `module`.
        takes_working_dir: Whether the constructor accepts `working_dir=`.
        local_only: Skipped when the agent runs against a remote sandbox
            (the tools shell out on the host).
        needs_git_tools: Skipped when git tools are disabled for the agent.
    """

    name: str
    summary: str
    module: str
    class_name: str
    takes_working_dir: bool = True
    local_only: bool = False
    needs_git_tools: bool = False


# Order is the order the middleware were attached in before they became
# opt-in; `build_group_middleware` preserves it so enabling every group
# reproduces the previous stack exactly.
TOOL_GROUPS: tuple[ToolGroup, ...] = (
    ToolGroup(
        "worktree",
        "Create, list, merge and remove git worktrees",
        "bog_agents.middleware.worktree",
        "WorktreeMiddleware",
        local_only=True,
        needs_git_tools=True,
    ),
    ToolGroup(
        "context",
        "Index the codebase, retrieve context, save and list memories",
        "bog_agents.middleware.smart_context",
        "SmartContextMiddleware",
    ),
    ToolGroup(
        "branches",
        "Conversation branches and scoped remember / recall",
        "bog_agents.middleware.conversation_branch",
        "ConversationBranchMiddleware",
    ),
    ToolGroup(
        "images",
        "Analyze images, paste from the clipboard, diagrams, screenshot-to-code",
        "bog_agents.middleware.image_input",
        "ImageInputMiddleware",
    ),
    ToolGroup(
        "browser",
        "Preview servers plus `web_fetch` / `api_request` (the core set already has `fetch_url` and `http_request`)",
        "bog_agents.middleware.browser_agent",
        "BrowserAgentMiddleware",
    ),
    ToolGroup(
        "pr",
        "Pull requests, PR comments, conflict resolution and `git bisect`",
        "bog_agents.middleware.pr_management",
        "PRManagementMiddleware",
        local_only=True,
    ),
    ToolGroup(
        "testing",
        "Test skeletons, coverage, benchmarks and dependency audit",
        "bog_agents.middleware.test_generation",
        "TestGenerationMiddleware",
    ),
    ToolGroup(
        "enterprise",
        "Audit log, usage analytics, team roles and compliance policies",
        "bog_agents.middleware.enterprise",
        "EnterpriseMiddleware",
    ),
    ToolGroup(
        "models",
        "List, compare and recommend models",
        "bog_agents.middleware.multi_model",
        "MultiModelMiddleware",
        takes_working_dir=False,
    ),
    ToolGroup(
        "codeintel",
        "Import analysis, codebase health, changelog, infra and migration plans",
        "bog_agents.middleware.code_intelligence",
        "CodeIntelligenceMiddleware",
    ),
    ToolGroup(
        "plugins",
        "Install and toggle plugins, create and publish skills",
        "bog_agents.middleware.plugin_system",
        "PluginSystemMiddleware",
        takes_working_dir=False,
    ),
    ToolGroup(
        "notifications",
        "Desktop notifications, clipboard, progress tracking, session naming",
        "bog_agents.middleware.notifications",
        "NotificationsMiddleware",
        takes_working_dir=False,
    ),
)

GROUP_NAMES: tuple[str, ...] = tuple(group.name for group in TOOL_GROUPS)


def parse_groups(raw: object) -> tuple[frozenset[str], tuple[str, ...]]:
    """Parse a `tools.groups` value.

    Args:
        raw: The configured value: a comma- or space-separated string, a list
            of names (a TOML array), or `None`.

    Returns:
        `(enabled, unknown)`: the recognised group names and, in input order,
        any names that match no group. `all` enables every group.
    """
    if raw is None:
        return frozenset(), ()
    if isinstance(raw, str):
        tokens = raw.replace(",", " ").split()
    elif isinstance(raw, (list, tuple, set, frozenset)):
        tokens = [str(item) for item in raw]
    else:
        tokens = [str(raw)]

    enabled: set[str] = set()
    unknown: list[str] = []
    for token in tokens:
        name = token.strip().lower()
        if name in _NO_GROUPS:
            continue
        if name == ALL_GROUPS:
            enabled.update(GROUP_NAMES)
        elif name in GROUP_NAMES:
            enabled.add(name)
        elif name not in unknown:
            unknown.append(name)
    return frozenset(enabled), tuple(unknown)


def enabled_groups() -> frozenset[str]:
    """Return the groups enabled by env var or `config.toml`.

    Unknown names are logged and ignored, so a typo costs the user one group
    rather than the session.
    """
    from bog_agents_cli.config_manifest import resolve_option

    try:
        raw = resolve_option(OPTION_KEY)
    except Exception:  # a config read must never stop the agent from building
        logger.warning(
            "Could not resolve %s; no optional tool groups enabled",
            OPTION_KEY,
            exc_info=True,
        )
        return frozenset()
    enabled, unknown = parse_groups(raw)
    if unknown:
        logger.warning(
            "Ignoring unknown tool group(s) in %s: %s", OPTION_KEY, ", ".join(unknown)
        )
    return enabled


def build_group_middleware(
    enabled: Iterable[str],
    *,
    working_dir: str | Path,
    remote_sandbox: bool = False,
    git_tools: bool = True,
) -> list[Any]:
    """Instantiate the middleware for each enabled group, in canonical order.

    Args:
        enabled: Group names to attach.
        working_dir: Directory the tools operate in.
        remote_sandbox: Whether the agent runs against a remote sandbox;
            `local_only` groups are skipped.
        git_tools: Whether git tools are enabled; groups that need them are
            skipped otherwise.

    Returns:
        The middleware instances. A group whose module cannot be imported is
        logged and skipped: an optional tool set must never stop the agent
        from being built.
    """
    wanted = set(enabled)
    built: list[Any] = []
    for group in TOOL_GROUPS:
        if group.name not in wanted:
            continue
        if (group.local_only and remote_sandbox) or (
            group.needs_git_tools and not git_tools
        ):
            continue
        try:
            cls = getattr(importlib.import_module(group.module), group.class_name)
            built.append(
                cls(working_dir=working_dir) if group.takes_working_dir else cls()
            )
        except Exception:
            logger.warning(
                "Tool group %r could not be loaded; skipping", group.name, exc_info=True
            )
    return built


def group_tool_stats(group: ToolGroup) -> tuple[int, int]:
    """Return `(tool count, schema tokens)` for a group, or `(0, 0)` if it cannot be loaded."""
    from bog_agents.token_audit import tool_schema_tokens

    try:
        cls = getattr(importlib.import_module(group.module), group.class_name)
        instance = cls(working_dir=Path.cwd()) if group.takes_working_dir else cls()
        tools = list(getattr(instance, "tools", None) or ())
        return len(tools), sum(tool_schema_tokens(tool) for tool in tools)
    except Exception:
        logger.debug("Could not measure tool group %r", group.name, exc_info=True)
        return 0, 0


def save_tool_groups(groups: Iterable[str], config_path: Path | None = None) -> bool:
    """Persist the enabled groups to `[tools].groups` in `config.toml`.

    Args:
        groups: Group names to enable. An empty iterable removes the key.
        config_path: Config file to write. Defaults to `~/.bog-agents/config.toml`.

    Returns:
        `True` when the file was written, `False` on an I/O or parse error
        (the existing file is left untouched).
    """
    import tomllib

    import tomli_w

    if config_path is None:
        from bog_agents_cli.model_config import DEFAULT_CONFIG_PATH

        config_path = DEFAULT_CONFIG_PATH

    wanted = set(groups)
    ordered = [name for name in GROUP_NAMES if name in wanted]
    value = ALL_GROUPS if len(ordered) == len(GROUP_NAMES) else ",".join(ordered)

    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {}
        if config_path.exists():
            with config_path.open("rb") as f:
                data = tomllib.load(f)
        section = data.setdefault("tools", {})
        if not isinstance(section, dict):
            logger.error(
                "`tools` in %s is not a table; not overwriting it", config_path
            )
            return False
        if value:
            section["groups"] = value
        else:
            section.pop("groups", None)
            if not section:
                data.pop("tools", None)

        fd, tmp_path = tempfile.mkstemp(dir=config_path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                tomli_w.dump(data, f)
            Path(tmp_path).replace(config_path)
        except BaseException:
            with contextlib.suppress(OSError):
                Path(tmp_path).unlink()
            raise
    except (OSError, tomllib.TOMLDecodeError):
        logger.exception("Could not save tool groups to %s", config_path)
        return False
    return True


def _env_override() -> str | None:
    """Return the raw env var value when it is overriding `config.toml`."""
    from bog_agents_cli import _env_vars

    raw = os.environ.get(_env_vars.TOOL_GROUPS)
    return raw if raw is not None and raw.strip() else None


def render_status(enabled: Iterable[str]) -> str:
    """Render the `/tools` table: every group, its state, size and summary."""
    on = set(enabled)
    lines = ["Optional tool groups (core coding tools are always on):", ""]
    total_on = 0
    for group in TOOL_GROUPS:
        count, tokens = group_tool_stats(group)
        if group.name in on:
            total_on += tokens
        state = "on " if group.name in on else "off"
        size = f"{count} tools, ~{tokens:,} tok" if count else "unavailable"
        lines.append(f"  [{state}] {group.name:<14} {size:<24} {group.summary}")
    lines.append("")
    lines.append(f"Enabled groups add ~{total_on:,} tokens to every model request.")
    lines.append(
        "Change with `/tools enable <group>...`, `/tools disable <group>...`, `/tools all` or `/tools none`."
    )
    if _env_override() is not None:
        from bog_agents_cli import _env_vars

        lines.append(
            f"Note: {_env_vars.TOOL_GROUPS} is set and overrides config.toml for this process."
        )
    return "\n".join(lines)


_USAGE = "Usage: /tools [status] | enable <group>... | disable <group>... | all | none"


def run_tools_command(command: str, *, config_path: Path | None = None) -> str:
    """Run `/tools ...` and return the text to show.

    Args:
        command: The command line, with or without the leading `/tools`.
        config_path: Config file to edit (tests pass a temporary one).

    Returns:
        The status table, or a confirmation / error message.
    """
    words = command.strip().split()
    if words and words[0].lstrip("/").lower() == "tools":
        words = words[1:]
    verb = words[0].lower() if words else "status"
    names = words[1:]

    current = enabled_groups()
    if verb in {"status", "list", "ls"}:
        return render_status(current)

    if verb in {"all", "none"}:
        if names:
            return _USAGE
        target = frozenset(GROUP_NAMES) if verb == "all" else frozenset()
    elif verb in {"enable", "on", "disable", "off"}:
        if not names:
            return f"{_USAGE}\nGroups: {', '.join(GROUP_NAMES)}"
        chosen, unknown = parse_groups(names)
        if unknown:
            return f"Unknown tool group(s): {', '.join(unknown)}\nGroups: {', '.join(GROUP_NAMES)}"
        # Edit what is persisted, not what an env override makes effective.
        persisted, _ = parse_groups(_persisted_value(config_path))
        target = persisted | chosen if verb in {"enable", "on"} else persisted - chosen
    else:
        return f"Unknown subcommand: {verb}\n{_USAGE}"

    if not save_tool_groups(target, config_path):
        return (
            "Could not write the tool groups to config.toml (see the log for details)."
        )

    shown = ", ".join(name for name in GROUP_NAMES if name in target) or "none"
    message = f"Tool groups saved: {shown}.\nThe tool list is fixed when the agent starts, so this applies from the next session."
    if _env_override() is not None:
        from bog_agents_cli import _env_vars

        message += f"\nNote: {_env_vars.TOOL_GROUPS} is set and will keep overriding this until it is unset."
    return message


def _persisted_value(config_path: Path | None) -> object:
    """Return the raw `[tools].groups` value stored in `config.toml`, if any."""
    import tomllib

    if config_path is None:
        from bog_agents_cli.model_config import DEFAULT_CONFIG_PATH

        config_path = DEFAULT_CONFIG_PATH
    try:
        with config_path.open("rb") as f:
            section = tomllib.load(f).get("tools")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return section.get("groups") if isinstance(section, dict) else None
