"""The bog-agents home directory.

One rule for every module that keeps user-level state: `BOG_AGENTS_HOME` when
set, otherwise `~/.bog-agents`. The CLI and the daemon apply the same rule, so
one variable moves everything (a second profile, a test run, a container).
"""

from __future__ import annotations

import os
from pathlib import Path


def bog_agents_home() -> Path:
    """`$BOG_AGENTS_HOME` or `~/.bog-agents`.

    Read on every call, so a change within the process is honoured.

    Returns:
        The bog-agents home directory (not created here).
    """
    raw = os.environ.get("BOG_AGENTS_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bog-agents"
