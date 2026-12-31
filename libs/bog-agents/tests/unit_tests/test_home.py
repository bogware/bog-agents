"""`BOG_AGENTS_HOME` is the one rule for where the SDK keeps user-level state."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import bog_agents
from bog_agents._home import bog_agents_home

_PACKAGE = Path(bog_agents.__file__).parent
_DIRECT_HOME = re.compile(r"""Path\.home\(\)\s*/\s*["']\.bog-agents""")


def test_the_default_is_under_the_user_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOG_AGENTS_HOME", raising=False)

    assert bog_agents_home() == Path.home() / ".bog-agents"


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_override_is_ignored(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setenv("BOG_AGENTS_HOME", blank)

    assert bog_agents_home() == Path.home() / ".bog-agents"


def test_the_override_is_read_on_every_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "one"))
    assert bog_agents_home() == tmp_path / "one"

    monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "two"))
    assert bog_agents_home() == tmp_path / "two"


def test_the_session_registry_follows_the_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bog_agents import session_registry

    monkeypatch.delenv("BOG_AGENTS_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))

    assert session_registry.default_registry_dir() == tmp_path / "elsewhere" / "sessions"


def test_the_daemon_token_path_follows_the_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bog_agents.tools import daemon_tools

    monkeypatch.setenv("BOG_AGENTS_HOME", str(tmp_path / "elsewhere"))

    assert daemon_tools.default_token_path() == tmp_path / "elsewhere" / "daemon" / "token"
    assert daemon_tools.bog_agents_home is bog_agents_home


def test_no_module_builds_the_home_directory_by_hand() -> None:
    offenders = [
        f"{path.relative_to(_PACKAGE).as_posix()}:{number}"
        for path in sorted(_PACKAGE.rglob("*.py"))
        if path.name != "_home.py"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if _DIRECT_HOME.search(line)
    ]

    assert offenders == [], 'use `bog_agents._home.bog_agents_home()` instead of `Path.home() / ".bog-agents"`'
