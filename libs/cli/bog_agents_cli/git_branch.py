"""The current git branch, cached briefly per working directory.

Kept apart from `textual_adapter` so that a headless run can stamp a thread
with its branch without importing Textual.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from bog_agents.git_env import hardened_git_env

logger = logging.getLogger(__name__)

_git_branch_cache: dict[str, tuple[float, str | None]] = {}
"""Cache git-branch lookups by cwd as `(monotonic_ts, branch)` with a short TTL.

The TTL exists because a mid-session branch switch (an explicit `/branch`, a
`WorktreeMiddleware` switch, or a shell-tool `git checkout`) does not change the
process cwd, so a permanently-memoized entry would misattribute every later
checkpoint's `git_branch` metadata to the original branch.
"""

_GIT_BRANCH_CACHE_TTL_SECONDS = 2.5
"""Max age of a cached branch before `_get_git_branch` re-runs `git rev-parse`."""


def _get_git_branch() -> str | None:
    """Return the current git branch name, or None if not in a repo.

    Results are cached per-cwd for a short TTL (`_GIT_BRANCH_CACHE_TTL_SECONDS`)
    so a mid-session branch switch that never changes the process cwd (a shell
    `git checkout`, a `WorktreeMiddleware` switch) is picked up within a few
    seconds rather than being memoized for the life of the process.

    Returns:
        The current branch name, or None if not in a git repo / git is
        unavailable.
    """
    import subprocess  # noqa: S404

    try:
        cwd = str(Path.cwd())
    except OSError:
        logger.debug("Could not determine cwd for git branch lookup", exc_info=True)
        return None
    now = time.monotonic()
    cached = _git_branch_cache.get(cwd)
    if cached is not None and now - cached[0] < _GIT_BRANCH_CACHE_TTL_SECONDS:
        return cached[1]

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env=hardened_git_env(),
        )
        if result.returncode == 0:
            branch = result.stdout.strip() or None
            _git_branch_cache[cwd] = (now, branch)
            return branch
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        logger.debug("Could not determine git branch", exc_info=True)
    _git_branch_cache[cwd] = (now, None)
    return None


def _invalidate_git_branch_cache() -> None:
    """Drop the cached branch for the current cwd so the next lookup re-runs git.

    Called after an explicit in-CLI branch switch (`/branch create|switch`) so the
    status bar reflects the new branch immediately rather than waiting out the TTL.
    """
    try:
        cwd = str(Path.cwd())
    except OSError:
        _git_branch_cache.clear()
        return
    _git_branch_cache.pop(cwd, None)
