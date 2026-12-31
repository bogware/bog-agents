"""The daemon keeps its files where the CLI looks for them."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import bog_agents_daemon
from bog_agents_daemon._paths import bog_agents_home

_PACKAGE = Path(bog_agents_daemon.__file__).parent
_DIRECT_HOME = re.compile(r"""Path\.home\(\)\s*/\s*["']\.bog-agents""")


def test_the_default_is_under_the_user_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOG_AGENTS_HOME", raising=False)

    assert bog_agents_home() == Path.home() / ".bog-agents"


def test_the_override_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))

    assert bog_agents_home() == tmp_path / "elsewhere"


def test_no_module_builds_the_home_directory_by_hand() -> None:
    offenders = [
        f"{path.relative_to(_PACKAGE).as_posix()}:{number}"
        for path in sorted(_PACKAGE.rglob("*.py"))
        if path.name != "_paths.py"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if _DIRECT_HOME.search(line)
    ]

    assert offenders == []


def test_token_pid_and_store_follow_the_override(tmp_path: Path) -> None:
    """A fresh interpreter with `BOG_AGENTS_HOME` set keeps the daemon's files under it."""
    home = tmp_path / "elsewhere"
    code = (
        "import json\n"
        "from bog_agents_daemon import api, main, store\n"
        "print(json.dumps([str(api._TOKEN_FILE), str(main._TOKEN_FILE), str(main._PID_FILE), str(store._DAEMON_DIR)]))\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "BOG_AGENTS_HOME": str(home)},
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    paths = [Path(p) for p in json.loads(result.stdout.strip().splitlines()[-1])]
    assert all(p.is_relative_to(home / "daemon") for p in paths), paths
