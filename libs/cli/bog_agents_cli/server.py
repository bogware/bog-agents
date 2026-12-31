"""LangGraph server lifecycle management for the CLI.

Handles starting/stopping a `langgraph dev` server process and generating the
required `langgraph.json` configuration file.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import logging
import os
import subprocess  # noqa: S404
import sys
import tempfile
import time
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from collections.abc import Callable

    from bog_agents_cli._job_object import ChildJob
    from bog_agents_cli._parent_watch import ParentWatch

logger = logging.getLogger(__name__)

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 2024
_HEALTH_POLL_INTERVAL = 0.3
_HEALTH_TIMEOUT = 60
_SHUTDOWN_TIMEOUT = 5

# Cap server log at 5 MB. When exceeded we truncate-on-open. The
# server log captures the langgraph dev subprocess's stdout+stderr,
# which is where every tool execution, model call, and exception
# inside the graph surfaces. This is the file you tail when the agent
# stalls.
_SERVER_LOG_MAX_BYTES = 5 * 1024 * 1024


def _resolve_server_log_path(port: int) -> Path:
    """Return the per-port server log path under ``~/.bog-agents/logs``.

    A predictable path (rather than a random temp file) so the user can
    ``tail -f`` it the moment a stall is suspected. One file per port
    keeps concurrent CLI invocations from clobbering each other's logs.
    """
    from bog_agents_cli._env_vars import bog_agents_home

    log_dir = bog_agents_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"server-{port}.log"


def _sweep_old_server_logs(log_path: Path, host: str) -> None:
    """Drop the logs of finished sessions before opening a new one.

    Ports are picked fresh for every session, so each one leaves a
    `server-<port>.log` that nothing reopens. Best effort: a failure here
    must never stop the server from starting.
    """
    try:
        from bog_agents_cli.log_retention import sweep_server_logs

        result = sweep_server_logs(
            log_path.parent,
            port_in_use=lambda port: _port_in_use(host, port),
            protect=(log_path,),
        )
        if result.removed:
            logger.info(
                "Removed %d old server log(s), freeing %.1f MB",
                len(result.removed),
                result.freed_bytes / (1024 * 1024),
            )
    except Exception:
        logger.debug("server log retention sweep failed", exc_info=True)


def _port_in_use(host: str, port: int) -> bool:
    """Check if a port is already in use.

    Args:
        host: Host to check.
        port: Port to check.

    Returns:
        `True` if the port is in use.
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError:
            return True
        else:
            return False


def _find_free_port(host: str) -> int:
    """Find a free port on the given host.

    Args:
        host: Host to bind to.

    Returns:
        An available port number.
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def get_server_url(host: str = _DEFAULT_HOST, port: int = _DEFAULT_PORT) -> str:
    """Build the server base URL.

    Args:
        host: Server host.
        port: Server port.

    Returns:
        Base URL string.
    """
    return f"http://{host}:{port}"


def generate_langgraph_json(
    output_dir: str | Path,
    *,
    graph_ref: str = "./server_graph.py:graph",
    env_file: str | None = None,
    checkpointer_path: str | None = None,
) -> Path:
    """Generate a `langgraph.json` config file for `langgraph dev`.

    Args:
        output_dir: Directory to write the config file.
        graph_ref: Python module:variable reference to the graph.
        env_file: Optional path to an env file.
        checkpointer_path: Import path to an async context manager that yields a
            `BaseCheckpointSaver`. When set, the server persists checkpoint data
            to disk instead of in-memory.

    Returns:
        Path to the generated config file.
    """
    config: dict[str, Any] = {
        "dependencies": ["."],
        "graphs": {
            "agent": graph_ref,
        },
    }
    if env_file:
        config["env"] = env_file
    if checkpointer_path:
        config["checkpointer"] = {"path": checkpointer_path}

    output_path = Path(output_dir) / "langgraph.json"
    output_path.write_text(json.dumps(config, indent=2))
    return output_path


# ---------------------------------------------------------------------------
# Scoped env-var management
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _scoped_env_overrides(
    overrides: dict[str, str],
) -> Generator[None, None, None]:
    """Apply env-var overrides, rolling back only on exception.

    Separates the concern of temporary `os.environ` mutations from subprocess
    management, making both independently testable.

    On normal exit the overrides are left in place (the caller "keeps"
    them). On exception the previous values are restored so the next attempt
    starts from a known-good state.

    Args:
        overrides: Key/value pairs to set in `os.environ`.

    Yields:
        Control to the caller.
    """
    prev: dict[str, str | None] = {}
    for key, val in overrides.items():
        prev[key] = os.environ.get(key)
        os.environ[key] = val
    try:
        yield
    except Exception:
        for key, old_val in prev.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val
        raise


# ---------------------------------------------------------------------------
# Health checking
# ---------------------------------------------------------------------------


async def wait_for_server_healthy(
    url: str,
    *,
    timeout: float = _HEALTH_TIMEOUT,  # noqa: ASYNC109
    process: subprocess.Popen | None = None,
    read_log: Callable[[], str] | None = None,
) -> None:
    """Poll a LangGraph server health endpoint until it responds.

    Args:
        url: Server base URL (health endpoint is `{url}/ok`).
        timeout: Max seconds to wait.
        process: Optional subprocess handle; if the process exits early
            we fail fast instead of waiting for the timeout.
        read_log: Optional callable returning log file contents (for
            error messages on early exit).

    Raises:
        RuntimeError: If the server doesn't become healthy in time.
    """
    import httpx

    health_url = f"{url}/ok"
    deadline = time.monotonic() + timeout
    last_status: int | None = None
    last_exc: Exception | None = None

    while time.monotonic() < deadline:
        if process and process.poll() is not None:
            output = read_log() if read_log else ""
            msg = f"Server process exited with code {process.returncode}"
            if output:
                msg += f"\n{output[-3000:]}"
            raise RuntimeError(msg)

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(health_url, timeout=2)
                if resp.status_code == 200:
                    logger.info("Server is healthy at %s", url)
                    return
                last_status = resp.status_code
                logger.debug("Health check returned status %d", resp.status_code)
        except (httpx.TransportError, OSError) as exc:
            logger.debug("Health check attempt failed: %s", exc)
            last_exc = exc

        await asyncio.sleep(_HEALTH_POLL_INTERVAL)

    msg = f"Server did not become healthy within {timeout}s"
    if last_status is not None:
        msg += f" (last status: {last_status})"
    elif last_exc is not None:
        msg += f" (last error: {last_exc})"
    raise RuntimeError(msg)


# ---------------------------------------------------------------------------
# Server command / env construction
# ---------------------------------------------------------------------------


def _build_server_cmd(config_path: Path, *, host: str, port: int) -> list[str]:
    """Build the `langgraph dev` command line.

    Args:
        config_path: Path to the `langgraph.json` config file.
        host: Host to bind.
        port: Port to bind.

    Returns:
        Command argv list.
    """
    return [
        sys.executable,
        "-m",
        "langgraph_cli",
        "dev",
        "--host",
        host,
        "--port",
        str(port),
        "--no-browser",
        "--no-reload",
        # blockbuster's blocking-call detector aborts user runs on benign
        # sync calls (os.getcwd from realpath, file_system tool ops on
        # Windows). The CLI runs a single-user dev server where this guard
        # has no value — disable it explicitly.
        "--allow-blocking",
        "--config",
        str(config_path),
    ]


def _build_server_env() -> dict[str, str]:
    """Build the environment dict for the server subprocess.

    Copies `os.environ`, sets required flags, and strips auth-related variables
    that are not needed (and could interfere) for the local dev server.

    Returns:
        Environment dict for `subprocess.Popen`.
    """
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["LANGGRAPH_AUTH_TYPE"] = "noop"
    # Allow synchronous blocking I/O (e.g. boto3 in ChatBedrockConverse,
    # the local file_system tool's filesystem ops on Windows, the agent's
    # HITL middleware which calls os.getcwd via realpath). The CLI runs a
    # single-user local dev server where blockbuster's blocking-call
    # detection adds no value but produces false-positive aborts.
    #
    # Both env vars are honoured by langgraph_api so we set both; older
    # versions only respected LANGGRAPH_ALLOW_BLOCKING, newer versions
    # require BG_JOB_ISOLATED_LOOPS for full coverage of the worker loop.
    env["LANGGRAPH_ALLOW_BLOCKING"] = "true"
    # ``BG_JOB_ISOLATED_LOOPS`` was previously ``"true"`` to give each
    # background run its own asyncio loop — useful in multi-user
    # production where one run's blocking call shouldn't stall others.
    # In our single-user dev server it's actively harmful: the
    # ``ChatAnthropic`` instance is created ONCE at graph build (in the
    # main loop) and lazily initialises an ``AsyncAnthropic`` whose
    # underlying anyio primitives bind to whichever loop first uses it.
    # When run #2 dispatches to a fresh isolated loop, the cached
    # ``AsyncAnthropic`` (cached via ``@cached_property`` on the
    # instance) is reused but its primitives belong to run #1's
    # now-closed loop — every ``await`` deadlocks. The asyncio task
    # dump shows this as ``_agenerate_with_cache`` suspended on
    # ``async_generator_asend`` that never produces a chunk and no
    # httpx ``HTTP Request: POST .../v1/messages`` log line for the
    # wedged run.
    #
    # Setting this to ``"false"`` (the langgraph_runtime_inmem default
    # without the explicit override) keeps all background runs on a
    # single shared event loop. Trade-off: a blocking call in one run
    # *can* tie up other runs, but there's typically only one active
    # run at a time in interactive CLI usage. Correctness > theoretical
    # concurrency we don't actually exploit.
    env["BG_JOB_ISOLATED_LOOPS"] = "false"
    # `langgraph dev` asks PyPI for a newer `langgraph-api` on every start
    # and prints an upgrade hint. The CLI pins that package, the hint is not
    # the user's to act on, and a session start should not make a network
    # call nobody asked for.
    env.setdefault("LANGGRAPH_NO_VERSION_CHECK", "true")
    for key in (
        "LANGGRAPH_AUTH",
        "LANGGRAPH_CLOUD_LICENSE_KEY",
        "LANGSMITH_CONTROL_PLANE_API_KEY",
        "LANGSMITH_TENANT_ID",
    ):
        env.pop(key, None)
    return env


# ---------------------------------------------------------------------------
# ServerProcess
# ---------------------------------------------------------------------------


class ServerProcess:
    """Manages a `langgraph dev` server subprocess.

    Focuses on subprocess lifecycle (start, stop, restart) and health checking.
    Env-var management for restarts (e.g. configuration changes requiring a full
    restart) is handled by `_scoped_env_overrides`, keeping this class focused
    on process management.
    """

    def __init__(
        self,
        *,
        host: str = _DEFAULT_HOST,
        port: int = _DEFAULT_PORT,
        config_dir: str | Path | None = None,
        owns_config_dir: bool = False,
    ) -> None:
        """Initialize server process manager.

        Args:
            host: Host to bind the server to.
            port: Initial port to bind the server to.

                May be reassigned automatically by `start()` if the port is
                already in use.
            config_dir: Directory containing `langgraph.json`.
            owns_config_dir: When `True`, the server will delete `config_dir`
                on `stop()`.
        """
        self.host = host
        self.port = port
        self.config_dir = Path(config_dir) if config_dir else None
        self._owns_config_dir = owns_config_dir
        self._process: subprocess.Popen | None = None
        # Windows: the kernel-side "die with the parent" guarantee (see `_job_object`).
        self._child_job: ChildJob | None = None
        self._parent_watch: ParentWatch | None = None
        self._temp_dir: tempfile.TemporaryDirectory | None = None
        # File handle for the server log. Open during ``start()`` and
        # closed in ``stop()``. Path resolved by ``_resolve_server_log_path``.
        self._log_file: Any = None
        self._env_overrides: dict[str, str] = {}
        # ROADMAP #56: a server another session started and this one adopted.
        self._adopted_pid: int = 0

    @property
    def url(self) -> str:
        """Server base URL."""
        return get_server_url(self.host, self.port)

    @property
    def running(self) -> bool:
        """Whether the server process is running."""
        return self._process is not None and self._process.poll() is None

    def _read_log_file(self) -> str:
        """Read the server log file contents.

        Returns:
            Log file contents as a string (may be empty).
        """
        if self._log_file is None:
            return ""
        try:
            self._log_file.flush()
            return Path(self._log_file.name).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            logger.warning(
                "Failed to read server log file %s",
                self._log_file.name,
                exc_info=True,
            )
            return ""

    def log_path(self) -> Path | None:
        """Return the server log file path, or `None` if not started.

        Used by callers (e.g. ``remote_client``) that want to surface
        the path in user-facing error messages so the user can
        ``tail -f`` it directly.
        """
        if self._log_file is None:
            return None
        try:
            return Path(self._log_file.name)
        except (AttributeError, OSError):
            return None

    def tail_log(self, max_bytes: int = 4000) -> str:
        """Return the last `max_bytes` of the server log, or empty string.

        Best-effort: returns ``""`` if the log doesn't exist, can't be
        read, or is empty. Intended for inline embedding in user-facing
        error messages so a stalled run shows the actual server-side
        activity tail without forcing the user to chase a separate
        file path.
        """
        if self._log_file is None:
            return ""
        try:
            self._log_file.flush()
            path = Path(self._log_file.name)
            if not path.exists() or path.stat().st_size == 0:
                return ""
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(max(0, path.stat().st_size - max_bytes))
                return fh.read().strip()
        except OSError:
            logger.debug("Could not tail server log", exc_info=True)
            return ""

    async def start(
        self,
        *,
        timeout: float = _HEALTH_TIMEOUT,  # noqa: ASYNC109
    ) -> None:
        """Start the `langgraph dev` server and wait for it to be healthy.

        Args:
            timeout: Max seconds to wait for the server to become healthy.

        Raises:
            RuntimeError: If the server fails to start or become healthy.
        """
        if self.running:
            return

        work_dir = self.config_dir
        if work_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="bog_agents_server_")
            work_dir = Path(self._temp_dir.name)

        config_path = work_dir / "langgraph.json"
        if not config_path.exists():
            msg = (
                f"langgraph.json not found in {work_dir}. "
                "Call generate_langgraph_json() first."
            )
            raise RuntimeError(msg)

        # Concurrent CLI invocations all see the default port as free at the
        # same instant and race to bind it (Note #33). Always pick a fresh
        # ephemeral port unless the user explicitly overrode self.port to a
        # non-default value (e.g. tests pinning a known port).
        if self.port == _DEFAULT_PORT or _port_in_use(self.host, self.port):
            self.port = _find_free_port(self.host)
            logger.info("Allocated free port %d for langgraph dev", self.port)

        cmd = _build_server_cmd(config_path, host=self.host, port=self.port)
        env = _build_server_env()

        # Server log to a predictable, user-discoverable path under
        # ~/.bog-agents/logs/server-<port>.log. Previously we used an
        # anonymous tempfile, which made post-mortem debugging
        # impossible — when the agent stalled, the user couldn't find
        # the file with the actual server-side stack. We truncate at
        # 5 MB so it doesn't grow unbounded across long-running
        # sessions.
        log_path = _resolve_server_log_path(self.port)
        _sweep_old_server_logs(log_path, self.host)
        try:
            if log_path.exists() and log_path.stat().st_size > _SERVER_LOG_MAX_BYTES:
                log_path.unlink()
        except OSError:
            logger.debug(
                "Could not truncate %s; appending instead", log_path, exc_info=True
            )
        # Mode "w" truncates on open per server start so logs from a
        # prior crashed run don't bleed into the next one.
        self._log_file = log_path.open(  # closed in stop() or on Popen failure below
            "w", encoding="utf-8", buffering=1, errors="replace"
        )
        # CRITICAL visibility: announce the log path so the user can
        # ``tail -f`` it the instant they suspect a stall.
        logger.info(
            "Starting langgraph dev server (log: %s): %s", log_path, " ".join(cmd)
        )
        try:
            self._process = subprocess.Popen(  # noqa: S603, ASYNC220
                cmd,
                cwd=str(work_dir),
                env=env,
                stdout=self._log_file,
                stderr=subprocess.STDOUT,
            )
        except (OSError, ValueError):
            # Popen can fail synchronously (missing binary, bad cwd, fd
            # exhaustion). The log file handle has been opened but the
            # process never started — stop() won't be called, so we'd
            # leak the fd otherwise. Close eagerly and re-raise.
            try:
                self._log_file.close()
            except OSError:
                logger.debug(
                    "Failed to close log file after Popen failure", exc_info=True
                )
            self._log_file = None
            raise

        # Crash/teardown fallback: if the interpreter exits (SIGTERM, an
        # exception escaping before the owning async-context's __aexit__, or
        # a plain ``sys.exit``) without ``stop()`` being called, the
        # langgraph dev child would keep running and hold its port + SQLite
        # checkpointer. ``stop()`` is idempotent, so registering it here is
        # safe; ``stop()`` unregisters it on the normal path to avoid a
        # second no-op call at exit. Mirrors the terminal-restore atexit
        # pattern in main.py/app.py. (Does not cover SIGKILL.)
        atexit.register(self.stop)
        # A killed parent runs no atexit hook. On Windows a job object makes
        # the kernel end the child instead; elsewhere a watcher process does
        # it. `detach()` releases whichever one is in use.
        from bog_agents_cli._job_object import ChildJob
        from bog_agents_cli._parent_watch import ParentWatch

        self._child_job = ChildJob.assign(getattr(self._process, "_handle", 0) or 0)
        self._parent_watch = ParentWatch.start(
            self._process.pid, grace_seconds=_SHUTDOWN_TIMEOUT
        )

        try:
            await wait_for_server_healthy(
                self.url,
                timeout=timeout,
                process=self._process,
                read_log=self._read_log_file,
            )
        except Exception:
            self.stop()
            raise

    def _stop_process(self) -> None:
        """Stop only the server subprocess and its log file.

        Unlike `stop()`, this does NOT clean up the config directory or temp
        directory, so the server can be restarted with the same config.
        """
        if self._process is None:
            if self._adopted_pid:
                from bog_agents_cli._proc import terminate

                logger.info(
                    "Stopping adopted langgraph dev server (pid=%d)", self._adopted_pid
                )
                terminate(self._adopted_pid, force=True)
                self._adopted_pid = 0
            return

        # Before the server goes: once it has exited its pid can be reused,
        # and the watcher must not be left holding it.
        if self._parent_watch is not None:
            self._parent_watch.close()
            self._parent_watch = None

        if self._process.poll() is None:
            logger.info("Stopping langgraph dev server (pid=%d)", self._process.pid)
            try:
                # On Windows, SIGTERM is not reliably delivered to child
                # processes. Use terminate() which calls TerminateProcess()
                # on Windows and sends SIGTERM on POSIX — the correct
                # cross-platform graceful shutdown signal.
                self._process.terminate()
                self._process.wait(timeout=_SHUTDOWN_TIMEOUT)
            except subprocess.TimeoutExpired:
                logger.warning("Server did not stop gracefully, killing")
                self._process.kill()
                try:
                    self._process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    logger.warning(
                        "Server process pid=%d did not exit after SIGKILL",
                        self._process.pid,
                    )
            except OSError:
                logger.warning("Error stopping server", exc_info=True)

        self._process = None
        if self._child_job is not None:
            self._child_job.close()
            self._child_job = None

        if self._log_file is not None:
            # Close the handle but DO NOT delete the file. Server logs
            # are the primary diagnostic when a stall is suspected, and
            # the user can't tail a file that's been unlinked. Size is
            # capped at ``_SERVER_LOG_MAX_BYTES`` on next ``start()`` so
            # the file can't grow without bound across long sessions.
            try:
                self._log_file.close()
            except OSError:
                logger.debug("Failed to close server log handle", exc_info=True)
            self._log_file = None

    @classmethod
    def adopt(cls, url: str, pid: int) -> ServerProcess:
        """A handle for a server another session started (ROADMAP #56 attach).

        `stop()` terminates it by pid; `detach()` hands it on again.

        Args:
            url: The running server's base URL.
            pid: Its process id (0 when unknown — then `stop()` leaves it alone).

        Returns:
            A `ServerProcess` that owns no child and no config directory.
        """
        import urllib.parse

        parsed = urllib.parse.urlsplit(url)
        server = cls(
            host=parsed.hostname or _DEFAULT_HOST, port=parsed.port or _DEFAULT_PORT
        )
        server._adopted_pid = int(pid or 0)
        return server

    def detach(self) -> tuple[int, str]:
        """Let the server outlive this process (ROADMAP #56 `/detach`).

        Drops the atexit crash hook, this side's log handle and ownership of
        the config directory, so neither `stop()` nor interpreter exit touches
        the child. The child keeps its own copy of the log file descriptor.

        Returns:
            `(pid, url)` of the server left running.

        Raises:
            RuntimeError: When no server is running.
        """
        pid = self._process.pid if self._process is not None else self._adopted_pid
        if not pid:
            msg = "no running server to detach"
            raise RuntimeError(msg)
        if self._child_job is not None and not self._child_job.release():
            msg = "could not release the server from this process; it would stop when this session exits"
            raise RuntimeError(msg)
        self._child_job = None
        if self._parent_watch is not None and not self._parent_watch.release():
            msg = "could not release the server from this process; it would stop when this session exits"
            raise RuntimeError(msg)
        self._parent_watch = None
        atexit.unregister(self.stop)
        self._process = None
        self._adopted_pid = 0
        self._owns_config_dir = False
        self._temp_dir = None
        if self._log_file is not None:
            with contextlib.suppress(OSError):
                self._log_file.close()
            self._log_file = None
        return pid, self.url

    def stop(self) -> None:
        """Stop the server process and clean up all resources."""
        # Drop the crash-fallback hook registered in ``start()`` so a normal
        # shutdown doesn't leave a stale (no-op) callback to run at exit.
        # ``unregister`` is a no-op if the hook was never registered.
        atexit.unregister(self.stop)

        self._stop_process()

        if self._temp_dir is not None:
            try:
                self._temp_dir.cleanup()
            except OSError:
                logger.debug("Failed to clean up temp dir", exc_info=True)
            self._temp_dir = None

        if self._owns_config_dir and self.config_dir is not None:
            import shutil

            try:
                shutil.rmtree(self.config_dir)
            except OSError:
                logger.debug(
                    "Failed to clean up config dir %s", self.config_dir, exc_info=True
                )
            self._owns_config_dir = False

    def update_env(self, **overrides: str) -> None:
        """Stage env var overrides to apply on the next `restart()`.

        These are applied to `os.environ` immediately before the subprocess
        starts, keeping mutation scoped to the restart call.

        Args:
            **overrides: Key/value env var pairs
                (e.g., `DA_SERVER_MODEL="anthropic:claude-sonnet-4-6"`).
        """
        self._env_overrides.update(overrides)

    async def restart(self, *, timeout: float = _HEALTH_TIMEOUT) -> None:  # noqa: ASYNC109
        """Restart the server process, reusing the existing config directory.

        Stops the subprocess, then starts a new one. Any env overrides staged
        via `update_env()` are applied within a `_scoped_env_overrides` context
        manager so that failures automatically roll back the environment to the
        last known-good state.

        Args:
            timeout: Max seconds to wait for the server to become healthy.
        """
        logger.info("Restarting langgraph dev server")
        self._stop_process()

        with _scoped_env_overrides(self._env_overrides):
            await self.start(timeout=timeout)

        self._env_overrides.clear()

    async def __aenter__(self) -> Self:
        """Async context manager entry.

        Returns:
            The server process instance.
        """
        await self.start()
        return self

    async def __aexit__(self, *args: object) -> None:
        """Async context manager exit."""
        self.stop()
