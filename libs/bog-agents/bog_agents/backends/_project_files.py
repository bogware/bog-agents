"""Which files a search over a project should look at.

Walking every entry under a project root spends most of its time inside
directories nobody means to search: a virtualenv, `node_modules`, the VCS
database. The walk then runs out of its time budget there and returns a
partial list made mostly of dependency files, missing the source files the
caller asked about.

Two cheaper answers, in order of preference:

- Inside a git work tree, `git ls-files` (tracked plus untracked files that
  are not ignored) is the project by definition and takes milliseconds.
- Anywhere else, an `os.walk` that never descends into a small fixed set of
  dependency, cache and VCS directories.

Callers that name one of those directories explicitly, in the pattern or as
the search path, still get an unfiltered walk.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from typing import TYPE_CHECKING

from bog_agents.git_env import hardened_git_env

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

logger = logging.getLogger(__name__)

SKIPPED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".tox",
        ".nox",
    }
)
"""Directory names a project-wide search never descends into unless asked to.

Deliberately short: only names that are dependency trees, caches or VCS
internals by convention everywhere. `build`, `dist` and `target` are left
out because projects use those names for source, and git's ignore rules
cover them where they are build output.
"""

_GIT_TIMEOUT_SECONDS = 5.0
_PATH_SEPARATORS = re.compile(r"[\\/]+")
_GLOB_CHARS = frozenset("*?[]{}")


def names_skipped_dir(parts: Iterable[str]) -> bool:
    """Whether any path segment is one of `SKIPPED_DIR_NAMES`."""
    return any(part in SKIPPED_DIR_NAMES for part in parts)


def pattern_targets_skipped_dir(pattern: str) -> bool:
    """Whether a glob pattern names a skipped directory literally.

    `node_modules/react/**` and `**/.venv/**/site.py` do; `**/*.py` does not.
    A segment containing a wildcard is never treated as naming a directory.

    Args:
        pattern: The glob pattern.

    Returns:
        `True` when the search was explicitly aimed at a skipped directory.
    """
    segments = [segment for segment in _PATH_SEPARATORS.split(pattern) if segment]
    return names_skipped_dir(segment for segment in segments if not (_GLOB_CHARS & set(segment)))


def _git_ls_files(root: Path, *flags: str, timeout: float) -> list[str] | None:
    """Run one `git ls-files -z` under `root`; `None` when git cannot answer."""
    try:
        completed = subprocess.run(
            ["git", "ls-files", "-z", *flags],
            cwd=root,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=hardened_git_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("git ls-files unavailable in %s", root, exc_info=True)
        return None
    if completed.returncode != 0:
        return None
    return [entry for entry in completed.stdout.decode("utf-8", errors="replace").split("\0") if entry]


def git_listed_files(root: Path, *, timeout: float = _GIT_TIMEOUT_SECONDS) -> list[str] | None:
    """List the files git considers part of the project under `root`.

    Tracked files, including those inside checked-out submodules, plus
    untracked files that are not ignored. Paths are relative to `root` with
    forward slashes. An entry ending in `/` is a nested repository that git
    does not look inside.

    Args:
        root: Directory to list. It may be a subdirectory of the work tree.
        timeout: Seconds to wait for each git call.

    Returns:
        The relative paths, or `None` when `root` is not inside a git work
        tree, git is not installed, or a command failed or timed out.
    """
    tracked = _git_ls_files(root, "--cached", "--recurse-submodules", timeout=timeout)
    if tracked is None:
        return None
    untracked = _git_ls_files(root, "--others", "--exclude-standard", timeout=timeout)
    if untracked is None:
        return None
    # A file with merge conflicts is listed once per stage.
    return list(dict.fromkeys([*tracked, *untracked]))


def walk_files(root: Path, *, skip_dirs: frozenset[str] = SKIPPED_DIR_NAMES) -> Iterator[str]:
    """Yield every file under `root` without descending into `skip_dirs`.

    Paths come back as strings relative to `root` with forward slashes:
    building a `Path` per entry costs several times more than matching it,
    and most entries of a search are discarded unmatched.

    Symlinked directories are not followed. Unreadable directories are skipped.

    Args:
        root: Directory to walk.
        skip_dirs: Directory names to prune. Pass an empty set to walk everything.

    Yields:
        Relative file paths, directory by directory.
    """
    base = str(root)
    for directory, subdirectories, filenames in os.walk(base, onerror=lambda _error: None):
        if skip_dirs:
            subdirectories[:] = [name for name in subdirectories if name not in skip_dirs]
        relative_dir = directory[len(base) :].strip("\\/").replace("\\", "/")
        prefix = f"{relative_dir}/" if relative_dir else ""
        for filename in filenames:
            yield prefix + filename


def project_files(root: Path) -> tuple[Iterator[str], bool]:
    """The files a project-wide search under `root` should consider.

    Args:
        root: Directory to search.

    Returns:
        `(relative_paths, from_git)`. `from_git` is `True` when git supplied
        the list, which means ignored files are absent from it: a caller that
        finds no match there should fall back to `walk_files`.
    """
    listed = git_listed_files(root)
    if listed is None:
        return walk_files(root), False

    def _paths() -> Iterator[str]:
        for entry in listed:
            *directories, name = entry.split("/")
            # A virtualenv or `node_modules` nobody added to `.gitignore` is
            # reported by git as untracked files; it is still not the project.
            if names_skipped_dir(directories):
                continue
            if not name:
                # A nested repository: git lists the directory, not its files.
                yield from (entry + inner for inner in walk_files(root / entry))
            else:
                yield entry

    return _paths(), True
