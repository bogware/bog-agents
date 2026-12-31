"""Shared logging configuration for file-based tracing.

Two tiers of file logging are available:

1. **Always-on** (``WARNING`` and above) — writes to
   ``logs/bog_agents.log`` under the bog-agents home (``~/.bog-agents``, or
   ``BOG_AGENTS_HOME``). Rotated automatically so it
   never grows unbounded. No env-var needed; this is the default on
   every session so that errors and stack traces are always captured.

2. **Verbose debug** — activated by setting the ``BOG_AGENTS_DEBUG``
   environment variable. Lowers the file-log level to ``DEBUG`` and
   captures every log record for detailed post-mortem analysis. The
   file path can be overridden with ``BOG_AGENTS_DEBUG_FILE``.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from bog_agents_cli._env_vars import bog_agents_home

_DEFAULT_LOG_FILE: Path | None = None
"""Overrides the default log file when set. `None` means `<bog-agents home>/logs/bog_agents.log`."""
_MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB per file
_BACKUP_COUNT = 3  # keep up to 3 rotated files
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"

_ROLLOVER_RETRY_SECONDS = 60.0
"""How long to keep appending after a refused rotation before trying again."""


class _SharedRotatingFileHandler(RotatingFileHandler):
    """A rotating handler for a log file several processes write to.

    Windows refuses to rename a file another process has open, and every
    bog-agents process (a TUI, its server, a headless command) holds this one.
    Once the file passed its size limit, the stock handler failed the rename on
    every record and `logging` printed a traceback into the command's output.

    A refused rotation is not an error here: the record is appended to the file
    as it is, and rotation is tried again later, by this process or by whichever
    one finds the file free.
    """

    _retry_rollover_at = 0.0

    def shouldRollover(self, record: logging.LogRecord) -> bool:  # noqa: N802 - logging's own name
        """Skip the size check while a refused rotation is still cooling off."""
        if time.monotonic() < self._retry_rollover_at:
            return False
        return bool(super().shouldRollover(record))

    def doRollover(self) -> None:  # noqa: N802 - logging's own name
        """Rotate, or keep appending when another process holds the file."""
        try:
            super().doRollover()
        except OSError:
            self._retry_rollover_at = time.monotonic() + _ROLLOVER_RETRY_SECONDS
            if self.stream is None:
                self.stream = self._open()


# Module-level flag to avoid re-creating the shared handler for every caller.
_shared_handler: RotatingFileHandler | None = None
_shared_handler_unavailable = False
_active_log_path: Path | None = None


def _get_log_path() -> Path:
    """Return the log file path, respecting env-var overrides.

    Returns:
        Resolved log file path.
    """
    override = os.environ.get("BOG_AGENTS_DEBUG_FILE")
    if override:
        return Path(override)
    if _DEFAULT_LOG_FILE is not None:
        return _DEFAULT_LOG_FILE
    # Resolved when the handler is first needed, not at import, so that
    # `BOG_AGENTS_HOME` moves the log along with everything else kept there.
    return bog_agents_home() / "logs" / "bog_agents.log"


def _ensure_shared_handler() -> RotatingFileHandler | None:
    """Create (once) and return the shared rotating file handler.

    Returns:
        The shared handler, or ``None`` if the log file could not be opened.
    """
    global _active_log_path, _shared_handler, _shared_handler_unavailable  # noqa: PLW0603
    if _shared_handler is not None:
        return _shared_handler
    if _shared_handler_unavailable:
        return None

    preferred_path = _get_log_path()
    fallback_path = (
        Path(tempfile.gettempdir()) / "bog-agents" / "logs" / "bog_agents.log"
    )
    log_paths = [preferred_path]
    if not os.environ.get("BOG_AGENTS_DEBUG_FILE") and fallback_path != preferred_path:
        log_paths.append(fallback_path)

    last_error: OSError | None = None
    for log_path in log_paths:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = _SharedRotatingFileHandler(
                str(log_path),
                maxBytes=_MAX_LOG_BYTES,
                backupCount=_BACKUP_COUNT,
                encoding="utf-8",
            )
        except OSError as exc:
            last_error = exc
            continue

        is_debug = bool(os.environ.get("BOG_AGENTS_DEBUG"))
        handler.setLevel(logging.DEBUG if is_debug else logging.WARNING)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        _shared_handler = handler
        _active_log_path = log_path
        return handler

    _shared_handler_unavailable = True
    _active_log_path = None
    if os.environ.get("BOG_AGENTS_DEBUG_FILE") and last_error is not None:
        print(  # noqa: T201
            f"Warning: could not open log file {preferred_path}: {last_error}",
            file=sys.stderr,
        )
    return None


def configure_debug_logging(target: logging.Logger) -> None:
    """Attach the shared file handler to *target*.

    Always attaches at ``WARNING`` level so errors are captured without any
    configuration. When ``BOG_AGENTS_DEBUG`` is set, the handler level
    drops to ``DEBUG`` and the logger itself is set to ``DEBUG`` so that
    every record is written.

    Safe to call multiple times for the same logger — the shared handler
    is only added once.

    Args:
        target: Logger to configure.
    """
    handler = _ensure_shared_handler()
    if handler is None:
        return

    # Avoid adding the same handler twice when called from multiple modules.
    if handler in target.handlers:
        return

    target.addHandler(handler)

    is_debug = bool(os.environ.get("BOG_AGENTS_DEBUG"))
    if is_debug:
        target.setLevel(logging.DEBUG)


def get_log_path() -> Path:
    """Return the active log file path for display in the UI.

    Returns:
        The path to the current log file.
    """
    return _active_log_path or _get_log_path()
