"""`BOG_AGENTS_HOME` moves everything the CLI keeps under the home directory."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import bog_agents_cli
from bog_agents_cli._env_vars import bog_agents_home, expand_home_path

if TYPE_CHECKING:
    import pytest

_PACKAGE = Path(bog_agents_cli.__file__).parent
_DIRECT_HOME = re.compile(r"""Path\.home\(\)\s*/\s*["']\.bog-agents""")
_ALLOWED = {
    # The helper itself, and the documented default of `paths.home`.
    "_env_vars.py",
    "config_manifest.py",
}


def test_no_module_builds_the_home_directory_by_hand() -> None:
    offenders = [
        f"{path.relative_to(_PACKAGE).as_posix()}:{number}"
        for path in sorted(_PACKAGE.rglob("*.py"))
        if path.name not in _ALLOWED
        for number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if _DIRECT_HOME.search(line)
    ]

    assert offenders == [], (
        "use `bog_agents_home()` from `_env_vars` instead of "
        '`Path.home() / ".bog-agents"`'
    )


class TestExpandHomePath:
    def test_a_default_under_the_home_directory_follows_the_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))

        assert expand_home_path("~/.bog-agents/laws.md") == (
            tmp_path / "elsewhere" / "laws.md"
        )
        assert expand_home_path("~/.bog-agents") == tmp_path / "elsewhere"
        assert expand_home_path("~\\.bog-agents\\shared-memory.db") == (
            tmp_path / "elsewhere" / "shared-memory.db"
        )

    def test_any_other_path_is_expanded_as_usual(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))

        assert expand_home_path("~/notes/laws.md") == Path.home() / "notes" / "laws.md"
        assert expand_home_path(str(tmp_path / "laws.md")) == tmp_path / "laws.md"
        # A sibling whose name merely starts the same way is not the home directory.
        assert expand_home_path("~/.bog-agents-old/x") == (
            Path.home() / ".bog-agents-old" / "x"
        )


def test_user_settings_are_read_from_the_overridden_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bog_agents_cli._settings_cascade import save_user_section

    monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))

    written = save_user_section("example", {"answer": 42})

    assert written == bog_agents_home() / "settings.json"
    assert written.is_file()


_MODULE_CONSTANTS = """
import json
from bog_agents_cli import (
    auto_memory, cmd_benchmark, cmd_checkpoint, cmd_daemon, cmd_index,
    daemon_client, defaults_seeder, mcp_registry, pipeline, project_memory,
    prompt_library,
)
from bog_agents_cli.dreamscape import config as dreamscape_config
print(json.dumps({
    "auto_memory": str(auto_memory._GLOBAL_MEMORY),
    "benchmarks": str(cmd_benchmark._BENCHMARKS_DIR),
    "checkpoints": str(cmd_checkpoint._CHECKPOINTS_PATH),
    "daemon_dir": str(cmd_daemon._DAEMON_DIR),
    "index": str(cmd_index._INDEX_BASE),
    "daemon_token": str(daemon_client._TOKEN_FILE),
    "daemon_pid": str(daemon_client._PID_FILE),
    "seeder": str(defaults_seeder._BOG_DIR),
    "mcp_cache": str(mcp_registry._CACHE_PATH),
    "pipelines": str(pipeline._PIPELINES_DIR),
    "project_memory": str(project_memory._DEFAULT_CONFIG_DIR),
    "prompt_library": str(prompt_library._LIBRARY_PATH),
}))
"""


def test_paths_captured_at_import_follow_the_override(tmp_path: Path) -> None:
    """A fresh interpreter with `BOG_AGENTS_HOME` set keeps every constant under it."""
    import json

    home = tmp_path / "elsewhere"
    env = {**os.environ, "BOG_AGENTS_HOME": str(home)}

    result = subprocess.run(
        [sys.executable, "-c", _MODULE_CONSTANTS],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    paths = json.loads(result.stdout.strip().splitlines()[-1])
    outside = {
        name: value
        for name, value in paths.items()
        if not Path(value).is_relative_to(home)
    }
    assert outside == {}
