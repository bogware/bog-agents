"""Retention for the files the CLI writes under its home directory on its own.

Server logs are named after the port the server listened on, and ports are
picked fresh for every session, so each session leaves a file nothing ever
reopens. Crash dumps accumulate the same way. `plan_retention` is the pure
rule (newest N, a total size cap, a maximum age) and `sweep` applies it,
skipping anything the caller says is still in use.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path

logger = logging.getLogger(__name__)

SERVER_LOG_GLOB = "server-*.log"
SERVER_LOG_KEEP = 10
SERVER_LOG_MAX_TOTAL_BYTES = 50 * 1024 * 1024
SERVER_LOG_MAX_AGE_DAYS = 14.0

CRASH_DUMP_GLOB = "*.log"
CRASH_DUMP_KEEP = 20
CRASH_DUMP_MAX_AGE_DAYS = 30.0

_SECONDS_PER_DAY = 86_400.0


@dataclass(frozen=True)
class FileEntry:
    """One candidate file: what retention needs to know about it."""

    path: Path
    size: int
    mtime: float


@dataclass(frozen=True)
class SweepResult:
    """What a sweep removed and what it had to leave."""

    removed: tuple[Path, ...] = ()
    freed_bytes: int = 0
    skipped: tuple[Path, ...] = ()


def plan_retention(
    entries: Iterable[FileEntry],
    *,
    keep: int,
    max_total_bytes: int | None = None,
    max_age_days: float | None = None,
    now: float,
) -> list[FileEntry]:
    """Choose the files to delete.

    Files are ranked newest first. A file is deleted when it falls outside the
    newest `keep`, when it is older than `max_age_days`, or when keeping it
    would take the running total past `max_total_bytes`. The newest file is
    never deleted, whatever its size or age.

    Args:
        entries: Candidate files.
        keep: How many of the newest files to keep at most.
        max_total_bytes: Cap on the combined size of the kept files.
        max_age_days: Files last modified longer ago than this are deleted.
        now: Current time, in the same clock as `FileEntry.mtime`.

    Returns:
        The entries to delete, oldest first.
    """
    ranked = sorted(
        entries, key=lambda entry: (entry.mtime, str(entry.path)), reverse=True
    )
    doomed: list[FileEntry] = []
    kept_bytes = 0
    for index, entry in enumerate(ranked):
        if index == 0:
            kept_bytes += entry.size
            continue
        too_many = index >= max(keep, 1)
        too_old = (
            max_age_days is not None
            and now - entry.mtime > max_age_days * _SECONDS_PER_DAY
        )
        too_big = (
            max_total_bytes is not None and kept_bytes + entry.size > max_total_bytes
        )
        if too_many or too_old or too_big:
            doomed.append(entry)
        else:
            kept_bytes += entry.size
    doomed.reverse()
    return doomed


def scan(directory: Path, pattern: str) -> list[FileEntry]:
    """List the regular files in `directory` matching `pattern`; empty when it is unreadable."""
    entries: list[FileEntry] = []
    try:
        candidates = list(directory.glob(pattern))
    except OSError:
        return entries
    for path in candidates:
        try:
            stat = path.stat()
        except OSError:
            continue
        if path.is_file():
            entries.append(FileEntry(path=path, size=stat.st_size, mtime=stat.st_mtime))
    return entries


def sweep(
    directory: Path,
    pattern: str,
    *,
    keep: int,
    max_total_bytes: int | None = None,
    max_age_days: float | None = None,
    in_use: Callable[[Path], bool] | None = None,
    protect: Sequence[Path] = (),
    now: float | None = None,
) -> SweepResult:
    """Apply `plan_retention` to a directory. Never raises.

    Args:
        directory: Directory to sweep.
        pattern: Glob for the files retention owns. Nothing else is touched.
        keep: Passed to `plan_retention`.
        max_total_bytes: Passed to `plan_retention`.
        max_age_days: Passed to `plan_retention`.
        in_use: Returns `True` for a file another process is still writing;
            such a file is left alone.
        protect: Paths that must survive, e.g. the log about to be opened.
        now: Clock override for tests.

    Returns:
        What was removed and what was skipped.
    """
    try:
        protected = {path.resolve() for path in protect}
        doomed = plan_retention(
            scan(directory, pattern),
            keep=keep,
            max_total_bytes=max_total_bytes,
            max_age_days=max_age_days,
            now=time.time() if now is None else now,
        )
        removed: list[Path] = []
        skipped: list[Path] = []
        freed = 0
        for entry in doomed:
            if entry.path.resolve() in protected or (
                in_use is not None and _safe(in_use, entry.path)
            ):
                skipped.append(entry.path)
                continue
            try:
                entry.path.unlink()
            except OSError:
                # Windows refuses to delete a file another process holds open.
                skipped.append(entry.path)
                continue
            removed.append(entry.path)
            freed += entry.size
        return SweepResult(
            removed=tuple(removed), freed_bytes=freed, skipped=tuple(skipped)
        )
    except Exception:
        logger.debug("retention sweep of %s failed", directory, exc_info=True)
        return SweepResult()


def _safe(check: Callable[[Path], bool], path: Path) -> bool:
    """Run an `in_use` check; a check that raises counts as in use."""
    try:
        return bool(check(path))
    except Exception:
        return True


def server_log_port(path: Path) -> int | None:
    """The port a `server-<port>.log` file belongs to, or `None`."""
    stem = path.stem
    prefix = "server-"
    if not stem.startswith(prefix):
        return None
    try:
        return int(stem[len(prefix) :])
    except ValueError:
        return None


def sweep_server_logs(
    log_dir: Path, *, port_in_use: Callable[[int], bool], protect: Sequence[Path] = ()
) -> SweepResult:
    """Drop old per-port server logs, leaving the log of any server still listening.

    Args:
        log_dir: The `logs` directory under the CLI home.
        port_in_use: Whether something is listening on a port (another live session).
        protect: Paths to keep regardless.

    Returns:
        What was removed and what was skipped.
    """

    def _in_use(path: Path) -> bool:
        port = server_log_port(path)
        return port is not None and port_in_use(port)

    return sweep(
        log_dir,
        SERVER_LOG_GLOB,
        keep=SERVER_LOG_KEEP,
        max_total_bytes=SERVER_LOG_MAX_TOTAL_BYTES,
        max_age_days=SERVER_LOG_MAX_AGE_DAYS,
        in_use=_in_use,
        protect=protect,
    )


def sweep_crash_dumps(crash_dir: Path) -> SweepResult:
    """Keep the newest crash dumps and drop the rest."""
    return sweep(
        crash_dir,
        CRASH_DUMP_GLOB,
        keep=CRASH_DUMP_KEEP,
        max_age_days=CRASH_DUMP_MAX_AGE_DAYS,
    )
