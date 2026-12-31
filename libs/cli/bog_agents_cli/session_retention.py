"""Keep `sessions.db` from growing without bound.

The checkpointer writes one row per graph step, and each row holds the whole
conversation so far, so a thread's footprint grows with the square of its
length: a three-turn session with six tool calls a turn is 120 checkpoints.
Only the last one is needed to resume a thread, and the last one of each turn
to rewind to that turn.

Two operations, both on a database path so they run against a copy in tests:

- `compact` drops the mid-turn checkpoints of threads nobody is using right
  now. No conversation content is lost; `/rewind` can afterwards reach each
  turn's end rather than each step inside it.
- `prune` deletes whole threads by age or count. This one loses data and only
  runs when asked.

Synchronous `sqlite3` on purpose: these are maintenance passes run from a
worker thread or a subcommand, never from the event loop.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import time
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_IDLE_SECONDS = 3600.0
"""A thread touched more recently than this may have a run in flight; `compact` leaves it alone."""

_BUSY_TIMEOUT_MS = 5_000
_TURN_START = "input"
_STEP = "loop"
_MB = 1024 * 1024


@dataclass(frozen=True)
class CheckpointRef:
    """One root-namespace checkpoint: its id and the `source` recorded in its metadata."""

    checkpoint_id: str
    source: str | None


@dataclass(frozen=True)
class DatabaseUsage:
    """Size of the sessions database."""

    threads: int = 0
    checkpoints: int = 0
    writes: int = 0
    file_bytes: int = 0


@dataclass
class CompactResult:
    """Outcome of a `compact` pass."""

    threads_seen: int = 0
    threads_compacted: int = 0
    threads_skipped_active: int = 0
    checkpoints_removed: int = 0
    writes_removed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    vacuumed: bool = False
    dry_run: bool = False

    @property
    def bytes_freed(self) -> int:
        """Bytes the database file shrank by; zero until a vacuum has run."""
        return max(self.bytes_before - self.bytes_after, 0)


@dataclass
class PruneResult:
    """Outcome of a `prune` pass."""

    thread_ids: list[str] = field(default_factory=list)
    checkpoints_removed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    vacuumed: bool = False
    dry_run: bool = False


def checkpoints_to_keep(checkpoints: Sequence[CheckpointRef]) -> set[str]:
    """Choose which of a thread's root checkpoints survive compaction.

    Kept: the first checkpoint (it carries the thread's creation time), the
    last (the state a resume starts from), every checkpoint that is not a
    plain step (turn starts, manual state updates, forks), and the checkpoint
    just before every turn start, which is the finished state of the previous
    turn and what a rewind wants.

    Turn starts are kept even though the checkpoint before them holds nearly
    the same state: they are what marks that checkpoint as a turn end, so a
    second pass over a compacted thread keeps exactly the same rows.

    Args:
        checkpoints: The thread's root-namespace checkpoints, oldest first.

    Returns:
        The ids to keep.
    """
    if not checkpoints:
        return set()
    keep = {checkpoints[0].checkpoint_id, checkpoints[-1].checkpoint_id}
    for index, ref in enumerate(checkpoints):
        if ref.source == _STEP:
            continue
        keep.add(ref.checkpoint_id)
        if ref.source == _TURN_START and index > 0:
            keep.add(checkpoints[index - 1].checkpoint_id)
    return keep


def database_usage(db_path: Path) -> DatabaseUsage:
    """Count threads, checkpoints and writes; zeros when there is no database yet."""
    if not db_path.exists():
        return DatabaseUsage()
    with _connect(db_path) as conn:
        if not _table_exists(conn, "checkpoints"):
            return DatabaseUsage(file_bytes=_file_bytes(db_path))
        threads, checkpoints = conn.execute(
            "SELECT COUNT(DISTINCT thread_id), COUNT(*) FROM checkpoints"
        ).fetchone()
        writes = (
            conn.execute("SELECT COUNT(*) FROM writes").fetchone()[0]
            if _table_exists(conn, "writes")
            else 0
        )
    return DatabaseUsage(
        threads=threads,
        checkpoints=checkpoints,
        writes=writes,
        file_bytes=_file_bytes(db_path),
    )


def compact(
    db_path: Path,
    *,
    thread_ids: Iterable[str] | None = None,
    idle_seconds: float = DEFAULT_IDLE_SECONDS,
    now: float | None = None,
    vacuum: bool = True,
    dry_run: bool = False,
) -> CompactResult:
    """Drop the mid-turn checkpoints of idle threads.

    In the root namespace `checkpoints_to_keep` decides. In every other
    namespace (subagents and subgraphs) only the newest checkpoint is kept:
    it is all a resume or a persistent subagent ever reads. Writes go with
    the checkpoints they belong to.

    Args:
        db_path: The sessions database.
        thread_ids: Limit the pass to these threads. `None` means all of them.
        idle_seconds: Skip threads updated more recently than this, since a run
            may be writing to them. Pass `0` to compact regardless.
        now: Clock override for tests (seconds since the epoch).
        vacuum: Rebuild the file afterwards so the freed space goes back to
            the filesystem. Skipped when another connection holds the database.
        dry_run: Count what would go without deleting anything.

    Returns:
        What the pass did.
    """
    result = CompactResult(dry_run=dry_run, bytes_before=_file_bytes(db_path))
    result.bytes_after = result.bytes_before
    if not db_path.exists():
        return result
    current = time.time() if now is None else now
    with _connect(db_path) as conn:
        if not _table_exists(conn, "checkpoints"):
            return result
        has_writes = _table_exists(conn, "writes")
        wanted = set(thread_ids) if thread_ids is not None else None
        for thread_id, updated_at in _threads(conn):
            if wanted is not None and thread_id not in wanted:
                continue
            result.threads_seen += 1
            if idle_seconds > 0 and _is_recent(updated_at, current, idle_seconds):
                result.threads_skipped_active += 1
                continue
            removed, writes_removed = _compact_thread(
                conn, thread_id, has_writes=has_writes, dry_run=dry_run
            )
            if removed:
                result.threads_compacted += 1
                result.checkpoints_removed += removed
                result.writes_removed += writes_removed
        if not dry_run:
            conn.commit()
    if vacuum and not dry_run and result.checkpoints_removed:
        result.vacuumed = _vacuum(db_path)
    result.bytes_after = _file_bytes(db_path)
    return result


def prune(
    db_path: Path,
    *,
    older_than_days: float | None = None,
    keep: int | None = None,
    now: float | None = None,
    vacuum: bool = True,
    dry_run: bool = False,
) -> PruneResult:
    """Delete whole threads by age, by count, or both.

    Args:
        db_path: The sessions database.
        older_than_days: Delete threads last updated longer ago than this. A
            thread with no recorded update time is never deleted by age.
        keep: Keep at most this many of the most recently updated threads.
        now: Clock override for tests (seconds since the epoch).
        vacuum: Rebuild the file afterwards.
        dry_run: Report what would go without deleting anything.

    Returns:
        The threads removed (or that would be).

    Raises:
        ValueError: If neither `older_than_days` nor `keep` is given, or either is negative.
    """
    if older_than_days is None and keep is None:
        msg = "prune needs older_than_days, keep, or both"
        raise ValueError(msg)
    if (older_than_days is not None and older_than_days < 0) or (
        keep is not None and keep < 0
    ):
        msg = "older_than_days and keep must not be negative"
        raise ValueError(msg)
    result = PruneResult(dry_run=dry_run, bytes_before=_file_bytes(db_path))
    result.bytes_after = result.bytes_before
    if not db_path.exists():
        return result
    current = time.time() if now is None else now
    with _connect(db_path) as conn:
        if not _table_exists(conn, "checkpoints"):
            return result
        threads = sorted(
            _threads(conn),
            key=lambda row: (_epoch(row[1]) or 0.0, row[0]),
            reverse=True,
        )
        doomed: list[str] = []
        for rank, (thread_id, updated_at) in enumerate(threads):
            stamp = _epoch(updated_at)
            too_old = (
                older_than_days is not None
                and stamp is not None
                and current - stamp > older_than_days * 86_400.0
            )
            too_many = keep is not None and rank >= keep
            if too_old or too_many:
                doomed.append(thread_id)
        result.thread_ids = doomed
        tables = [
            name for name in ("writes", "thread_metadata") if _table_exists(conn, name)
        ]
        for thread_id in doomed:
            count = conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (thread_id,)
            ).fetchone()[0]
            result.checkpoints_removed += count
            if dry_run:
                continue
            conn.execute("DELETE FROM checkpoints WHERE thread_id = ?", (thread_id,))
            for table in tables:
                conn.execute(f"DELETE FROM {table} WHERE thread_id = ?", (thread_id,))  # noqa: S608 - table names are literals above
        if not dry_run:
            conn.commit()
    if vacuum and not dry_run and doomed:
        result.vacuumed = _vacuum(db_path)
    result.bytes_after = _file_bytes(db_path)
    return result


def _compact_thread(
    conn: sqlite3.Connection, thread_id: str, *, has_writes: bool, dry_run: bool
) -> tuple[int, int]:
    """Compact one thread; returns `(checkpoints removed, writes removed)`."""
    rows = conn.execute(
        "SELECT checkpoint_ns, checkpoint_id, json_extract(metadata, '$.source') FROM checkpoints WHERE thread_id = ? ORDER BY checkpoint_id",
        (thread_id,),
    ).fetchall()
    root = [
        CheckpointRef(checkpoint_id, source)
        for namespace, checkpoint_id, source in rows
        if not namespace
    ]
    keep_root = checkpoints_to_keep(root)
    # Rows are oldest first, so the last id seen for a namespace is its newest.
    newest_in_namespace = {
        namespace: checkpoint_id
        for namespace, checkpoint_id, _source in rows
        if namespace
    }
    doomed = [
        (namespace, checkpoint_id)
        for namespace, checkpoint_id, _source in rows
        if (
            checkpoint_id not in keep_root
            if not namespace
            else newest_in_namespace[namespace] != checkpoint_id
        )
    ]
    if not doomed:
        return 0, 0
    writes_removed = 0
    if has_writes:
        for namespace, checkpoint_id in doomed:
            if dry_run:
                writes_removed += conn.execute(
                    "SELECT COUNT(*) FROM writes WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                    (thread_id, namespace, checkpoint_id),
                ).fetchone()[0]
            else:
                cursor = conn.execute(
                    "DELETE FROM writes WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                    (thread_id, namespace, checkpoint_id),
                )
                writes_removed += max(cursor.rowcount, 0)
    if not dry_run:
        conn.executemany(
            "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
            [
                (thread_id, namespace, checkpoint_id)
                for namespace, checkpoint_id in doomed
            ],
        )
    return len(doomed), writes_removed


def _threads(conn: sqlite3.Connection) -> list[tuple[str, str | None]]:
    """Every thread with the newest `updated_at` recorded in its checkpoint metadata."""
    return conn.execute(
        "SELECT thread_id, MAX(json_extract(metadata, '$.updated_at')) FROM checkpoints GROUP BY thread_id"
    ).fetchall()


def _epoch(iso_timestamp: str | None) -> float | None:
    """Parse the ISO timestamp the CLI stores in checkpoint metadata; `None` when absent or malformed."""
    if not iso_timestamp:
        return None
    try:
        parsed = datetime.fromisoformat(iso_timestamp)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _is_recent(updated_at: str | None, now: float, idle_seconds: float) -> bool:
    """Whether a thread was touched within the idle window. Unknown age counts as idle."""
    stamp = _epoch(updated_at)
    return stamp is not None and now - stamp < idle_seconds


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        is not None
    )


def _file_bytes(db_path: Path) -> int:
    """Size of the database plus its write-ahead log."""
    total = 0
    for candidate in (db_path, db_path.with_name(db_path.name + "-wal")):
        with contextlib.suppress(OSError):
            total += candidate.stat().st_size
    return total


@contextlib.contextmanager
def _connect(db_path: Path) -> Generator[sqlite3.Connection, None, None]:
    conn = sqlite3.connect(str(db_path), timeout=_BUSY_TIMEOUT_MS / 1000)
    try:
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        yield conn
    finally:
        conn.close()


def _vacuum(db_path: Path) -> bool:
    """Rebuild the file to return freed pages; `False` when the database is busy."""
    try:
        conn = sqlite3.connect(
            str(db_path), timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None
        )
    except sqlite3.Error:
        return False
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        logger.debug("vacuum of %s skipped", db_path, exc_info=True)
        return False
    finally:
        conn.close()
    return True


def format_bytes(count: int) -> str:
    """Render a byte count in MB with one decimal."""
    return f"{count / _MB:.1f} MB"


# ---------------------------------------------------------------------------
# Command surface: `/threads compact|prune|usage`, `bog-agents threads ...`
# ---------------------------------------------------------------------------

AUTO_COMPACT_OPTION = "sessions.auto_compact"

MAINTENANCE_VERBS = ("compact", "prune", "usage")

USAGE_TEXT = (
    "Usage:\n"
    "  threads usage                               size of the sessions database\n"
    "  threads compact [--all] [--dry-run]         drop mid-turn checkpoints of idle threads (no conversation is lost)\n"
    "  threads prune --older-than <days> [--keep <n>] [--dry-run]\n"
    "                                              delete whole threads by age and/or count"
)


def default_db_path() -> Path:
    """The sessions database the CLI is using."""
    from bog_agents_cli.sessions import get_db_path

    return get_db_path()


def _flag_value(words: list[str], flag: str) -> str | None:
    """Pop `--flag value` or `--flag=value` from `words`; `None` when the flag is absent.

    Raises:
        ValueError: If the flag is last on the line with no value after it.
    """
    for index, word in enumerate(words):
        if word == flag:
            if index + 1 >= len(words):
                msg = f"{flag} needs a value"
                raise ValueError(msg)
            value = words[index + 1]
            del words[index : index + 2]
            return value
        if word.startswith(flag + "="):
            del words[index]
            return word[len(flag) + 1 :]
    return None


def _flag(words: list[str], flag: str) -> bool:
    """Pop a boolean `--flag` from `words`."""
    if flag in words:
        words.remove(flag)
        return True
    return False


def run_maintenance(
    verb: str, args: Sequence[str] = (), *, db_path: Path | None = None
) -> tuple[bool, str]:
    """Run one maintenance verb and describe the outcome.

    Args:
        verb: `usage`, `compact` or `prune`.
        args: The words after the verb.
        db_path: Database to work on. Defaults to the CLI's sessions database.

    Returns:
        `(ok, text)`; `ok` is `False` for a usage error.
    """
    path = db_path or default_db_path()
    words = list(args)
    try:
        if verb == "usage":
            return True, _describe_usage(database_usage(path))
        if verb == "compact":
            dry_run = _flag(words, "--dry-run")
            everything = _flag(words, "--all")
            if words:
                return False, f"Unknown argument: {words[0]}\n{USAGE_TEXT}"
            result = compact(
                path,
                idle_seconds=0 if everything else DEFAULT_IDLE_SECONDS,
                dry_run=dry_run,
            )
            return True, _describe_compact(result)
        if verb == "prune":
            dry_run = _flag(words, "--dry-run")
            older = _flag_value(words, "--older-than")
            keep = _flag_value(words, "--keep")
            if words:
                return False, f"Unknown argument: {words[0]}\n{USAGE_TEXT}"
            if older is None and keep is None:
                return (
                    False,
                    f"prune needs --older-than <days>, --keep <n>, or both.\n{USAGE_TEXT}",
                )
            pruned = prune(
                path,
                older_than_days=float(older.rstrip("dD"))
                if older is not None
                else None,
                keep=int(keep) if keep is not None else None,
                dry_run=dry_run,
            )
            if not dry_run and pruned.thread_ids:
                _invalidate_listing_cache()
            return True, _describe_prune(pruned)
    except ValueError as exc:
        return False, f"{exc}\n{USAGE_TEXT}"
    except sqlite3.Error as exc:
        return (
            False,
            f"The sessions database is busy or unreadable ({exc}). Try again when no turn is running.",
        )
    return False, USAGE_TEXT


def run_maintenance_command(command: str) -> str:
    """Text for `/threads compact|prune|usage ...` (the whole slash command line)."""
    words = command.split()
    if words and words[0].lstrip("/").lower() == "threads":
        words = words[1:]
    if not words or words[0].lower() not in MAINTENANCE_VERBS:
        return USAGE_TEXT
    return run_maintenance(words[0].lower(), words[1:])[1]


def _invalidate_listing_cache() -> None:
    """Forget cached thread listings so a pruned thread stops showing in `/threads`."""
    try:
        from bog_agents_cli.sessions import _invalidate_thread_listing_cache

        _invalidate_thread_listing_cache()
    except Exception:
        logger.debug("thread listing cache invalidation failed", exc_info=True)


def _describe_usage(usage: DatabaseUsage) -> str:
    text = (
        f"sessions.db: {format_bytes(usage.file_bytes)} in {usage.threads:,} threads, "
        f"{usage.checkpoints:,} checkpoints and {usage.writes:,} pending-write rows."
    )
    if usage.threads and usage.checkpoints > usage.threads * 4:
        text += "\n`threads compact --dry-run` shows what compaction would free."
    return text


def _describe_compact(result: CompactResult) -> str:
    verb = "Would remove" if result.dry_run else "Removed"
    lines = [
        f"{verb} {result.checkpoints_removed:,} mid-turn checkpoints and {result.writes_removed:,} pending-write rows "
        f"from {result.threads_compacted:,} of {result.threads_seen:,} threads. Every thread still resumes where it left off."
    ]
    if result.threads_skipped_active:
        lines.append(
            f"{result.threads_skipped_active:,} threads used in the last hour were left alone (`--all` includes them)."
        )
    if not result.dry_run and result.checkpoints_removed:
        if result.vacuumed:
            lines.append(
                f"sessions.db: {format_bytes(result.bytes_before)} -> {format_bytes(result.bytes_after)}."
            )
        else:
            lines.append(
                "The file is in use by another session, so it has not shrunk yet. Run this again when no other session is open."
            )
    return "\n".join(lines)


def _describe_prune(result: PruneResult) -> str:
    if not result.thread_ids:
        return "No threads match."
    verb = "Would delete" if result.dry_run else "Deleted"
    lines = [
        f"{verb} {len(result.thread_ids):,} threads ({result.checkpoints_removed:,} checkpoints)."
    ]
    if not result.dry_run:
        if result.vacuumed:
            lines.append(
                f"sessions.db: {format_bytes(result.bytes_before)} -> {format_bytes(result.bytes_after)}."
            )
        else:
            lines.append(
                "The file is in use by another session, so it has not shrunk yet."
            )
    return "\n".join(lines)


def auto_compact_enabled() -> bool:
    """Whether `sessions.auto_compact` is on. Any failure reading the option means off."""
    try:
        from bog_agents_cli.config_manifest import resolve_option

        return bool(resolve_option(AUTO_COMPACT_OPTION))
    except Exception:
        logger.debug("could not read %s", AUTO_COMPACT_OPTION, exc_info=True)
        return False


def start_auto_compact(*, db_path: Path | None = None) -> bool:
    """Compact idle threads on a background thread unless the user turned it off.

    Called when a session starts. Never blocks and never raises: the pass
    runs on a daemon thread and a failure is only logged.

    Args:
        db_path: Database to compact. Defaults to the CLI's sessions database.

    Returns:
        Whether a pass was started.
    """
    if not auto_compact_enabled():
        return False
    import threading

    def _run() -> None:
        try:
            result = compact(db_path or default_db_path())
            if result.checkpoints_removed:
                logger.info(
                    "auto-compact removed %d checkpoints from %d threads (%s -> %s)",
                    result.checkpoints_removed,
                    result.threads_compacted,
                    format_bytes(result.bytes_before),
                    format_bytes(result.bytes_after),
                )
        except Exception:
            logger.debug("auto-compact failed", exc_info=True)

    threading.Thread(
        target=_run, name="bog-agents-session-compact", daemon=True
    ).start()
    return True
