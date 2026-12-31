"""Where the daemon keeps its files.

The CLI and the SDK resolve the bog-agents home through `BOG_AGENTS_HOME`; the
daemon has to agree with them, or `bog-agents daemon status` looks for the
token and pid file in one place while the daemon writes them in another.
"""

from __future__ import annotations

import os
from pathlib import Path


def bog_agents_home() -> Path:
    """`$BOG_AGENTS_HOME` or `~/.bog-agents` (the same rule the CLI and SDK use).

    Returns:
        The bog-agents home directory (not created here).
    """
    raw = os.environ.get("BOG_AGENTS_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".bog-agents"
