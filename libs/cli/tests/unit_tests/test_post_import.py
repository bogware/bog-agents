"""`when_imported`: patch a module when it is loaded, without loading it first."""

from __future__ import annotations

import importlib
import inspect
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from bog_agents_cli._post_import import _PostImportFinder, when_imported

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from types import ModuleType


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A throwaway importable package `hookpkg` with a submodule `hookpkg.target`."""
    pkg = tmp_path / "hookpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "target.py").write_text(
        "VALUE = 'original'\n\ndef describe():\n    return VALUE\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    yield "hookpkg.target"
    for name in [n for n in sys.modules if n == "hookpkg" or n.startswith("hookpkg.")]:
        del sys.modules[name]
    sys.meta_path[:] = [
        finder for finder in sys.meta_path if not isinstance(finder, _PostImportFinder)
    ]


def test_the_callback_runs_when_the_module_is_imported_not_before(package: str) -> None:
    seen: list[ModuleType] = []

    when_imported(package, seen.append)

    assert seen == []
    assert package not in sys.modules
    module = importlib.import_module(package)
    assert seen == [module]


def test_the_patch_is_in_place_before_the_import_statement_returns(
    package: str,
) -> None:
    def _patch(module: ModuleType) -> None:
        module.VALUE = "patched"  # type: ignore[attr-defined]

    when_imported(package, _patch)
    module = importlib.import_module(package)

    assert module.describe() == "patched"


def test_an_already_imported_module_gets_the_callback_immediately(package: str) -> None:
    module = importlib.import_module(package)
    seen: list[ModuleType] = []

    when_imported(package, seen.append)

    assert seen == [module]


def test_the_callback_runs_once_and_the_finder_removes_itself(package: str) -> None:
    seen: list[ModuleType] = []
    when_imported(package, seen.append)

    importlib.import_module(package)
    importlib.reload(sys.modules["hookpkg"])
    importlib.import_module(package)

    assert len(seen) == 1
    assert not any(isinstance(finder, _PostImportFinder) for finder in sys.meta_path)


def test_a_failing_callback_does_not_break_the_import(package: str) -> None:
    def _boom(_module: ModuleType) -> None:
        msg = "boom"
        raise RuntimeError(msg)

    when_imported(package, _boom)

    assert importlib.import_module(package).VALUE == "original"


def test_the_wrapped_module_still_exposes_its_source(package: str) -> None:
    when_imported(package, lambda _module: None)
    module = importlib.import_module(package)

    assert "def describe" in inspect.getsource(module)
    assert module.__spec__ is not None
    assert module.__file__ is not None


def test_other_modules_are_untouched(package: str) -> None:
    seen: list[ModuleType] = []
    when_imported(package, seen.append)

    importlib.import_module("hookpkg")
    importlib.import_module("json")

    assert seen == []


def test_server_graph_patches_anthropic_only_once_it_is_imported() -> None:
    """Fresh interpreter: the hook is armed without loading the SDK, and patches on import."""
    code = (
        "import functools, sys\n"
        "from bog_agents_cli import server_graph\n"
        "print('BEFORE', 'anthropic' in sys.modules)\n"
        "from langchain_anthropic.chat_models import ChatAnthropic\n"
        "descriptor = ChatAnthropic.__dict__.get('_async_client')\n"
        "print('PATCHED', not isinstance(descriptor, functools.cached_property))\n"
    )
    env = {
        **__import__("os").environ,
        "DA_SERVER_MODEL": "ollama:qwen3:0.6b",
        "DA_SERVER_NO_MCP": "true",
    }
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
        env=env,
    )

    assert "BEFORE False" in result.stdout, result.stdout + result.stderr[-2000:]
    assert "PATCHED True" in result.stdout, result.stdout + result.stderr[-2000:]
