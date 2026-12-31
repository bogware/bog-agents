"""Run the agent graph in this process instead of behind a `langgraph dev` server.

A one-shot headless run (`-p` / `-n`) used to start the same server
subprocess the TUI uses: a second Python process that imports the whole stack
again, builds the model a second time and takes about ten seconds before the
first token. Nothing in a single non-interactive turn needs a server, so
`local_session` builds the compiled graph here and hands it to the same
stream loop.

What stays identical to the server path, on purpose:

* the checkpointer is the CLI's `sessions.db`, so `-r <thread>` resumes and
  `/threads` in the TUI sees headless runs;
* the tool list (web tools, MCP) and every `create_cli_agent` argument;
* the object returned is a compiled graph whose `astream` yields the same
  `(namespace, mode, data)` tuples `RemoteAgent.astream` produces.

The TUI keeps the server: detach / attach and the session queue depend on it.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

logger = logging.getLogger(__name__)

OPTION_KEY = "headless.in_process"
"""Manifest key: `false` sends headless runs back through the server subprocess."""


def in_process_enabled() -> bool:
    """Return whether headless runs should build the graph in this process.

    Returns:
        The `headless.in_process` option; `True` when it cannot be resolved.
    """
    from bog_agents_cli.config_manifest import resolve_option

    try:
        return bool(resolve_option(OPTION_KEY))
    except Exception:  # a config read must never decide whether a run can start
        logger.debug(
            "Could not resolve %s; running in-process", OPTION_KEY, exc_info=True
        )
        return True


@asynccontextmanager
async def local_session(
    *,
    model: BaseChatModel,
    assistant_id: str,
    auto_approve: bool = False,
    sandbox_type: str = "none",
    sandbox_id: str | None = None,
    sandbox_setup: str | None = None,
    enable_shell: bool = True,
    harness_profile: str | None = None,
    restricted: bool = False,
    plan_only: bool = False,
    mcp_config_path: str | None = None,
    no_mcp: bool = False,
    trust_project_mcp: bool | None = None,
    interactive: bool = False,
) -> AsyncGenerator[tuple[Any, None], None]:
    """Build the CLI agent in this process and keep its resources open for one run.

    Args:
        model: The chat model the caller already created (it is not built twice).
        assistant_id: Agent identifier.
        auto_approve: Auto-approve all tools.
        sandbox_type: Sandbox type, or `none`.
        sandbox_id: Existing sandbox ID to reuse.
        sandbox_setup: Path to a setup script for the sandbox.
        enable_shell: Enable shell execution tools.
        harness_profile: SDK harness profile key (`lean` for `--mini`), or `None`.
        restricted: `--restricted` trust profile (ROADMAP #48).
        plan_only: Headless planning pass, mutating tools never registered (ROADMAP #69).
        mcp_config_path: Path to an explicit MCP config.
        no_mcp: Disable MCP.
        trust_project_mcp: Trust project-level MCP servers.
        interactive: Whether a human can answer questions during the run.

    Yields:
        `(agent, None)`: the compiled graph, and `None` where the server
        session yields its process, so callers can treat both alike.

    Raises:
        FileNotFoundError: If `mcp_config_path` names a file that does not exist.
    """
    from bog_agents_cli.agent import create_cli_agent
    from bog_agents_cli.config import settings
    from bog_agents_cli.project_utils import ProjectContext
    from bog_agents_cli.sessions import get_checkpointer
    from bog_agents_cli.tools import fetch_url, http_request, web_search

    try:
        project_context: ProjectContext | None = ProjectContext.from_user_cwd(
            Path.cwd()
        )
    except OSError:
        logger.warning("Could not determine the working directory for the agent")
        project_context = None

    tools: list[Any] = [http_request, fetch_url]
    if settings.has_tavily:
        tools.append(web_search)

    async with AsyncExitStack() as stack:
        mcp_server_info: list[Any] | None = None
        if not no_mcp:
            from bog_agents_cli.mcp_tools import resolve_and_load_mcp_tools

            try:
                (
                    mcp_tools,
                    mcp_session_manager,
                    mcp_server_info,
                ) = await resolve_and_load_mcp_tools(
                    explicit_config_path=mcp_config_path,
                    no_mcp=no_mcp,
                    trust_project_mcp=trust_project_mcp,
                    project_context=project_context,
                )
            except FileNotFoundError:
                # An explicit --mcp-config that does not exist is the user's
                # mistake to hear about, not something to run without.
                raise
            except Exception:
                # Same policy as the server: one broken MCP server must not
                # stop the agent from starting.
                logger.warning(
                    "MCP tools could not be loaded; continuing without them",
                    exc_info=True,
                )
            else:
                tools.extend(mcp_tools)
                if mcp_session_manager is not None:
                    stack.push_async_callback(mcp_session_manager.cleanup)

        sandbox_backend = None
        resolved_sandbox = (
            sandbox_type if sandbox_type and sandbox_type != "none" else None
        )
        if resolved_sandbox:
            from bog_agents_cli.integrations.sandbox_factory import create_sandbox

            sandbox_backend = stack.enter_context(
                create_sandbox(
                    resolved_sandbox,
                    sandbox_id=sandbox_id,
                    setup_script_path=sandbox_setup,
                )
            )

        checkpointer = await stack.enter_async_context(get_checkpointer())

        agent, _backend = create_cli_agent(
            model=model,
            assistant_id=assistant_id,
            tools=tools,
            sandbox=sandbox_backend,
            sandbox_type=resolved_sandbox,
            interactive=interactive,
            auto_approve=auto_approve,
            harness_profile=harness_profile,
            restricted=restricted,
            plan_only=plan_only,
            enable_shell=enable_shell,
            mcp_server_info=mcp_server_info,
            cwd=project_context.user_cwd if project_context is not None else None,
            project_context=project_context,
            checkpointer=checkpointer,
        )
        yield agent, None
