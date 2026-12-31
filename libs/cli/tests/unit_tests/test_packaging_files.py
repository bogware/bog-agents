"""The standalone build's inputs are in the repository, not only on a developer's disk.

The 0.9.15 release built no Windows bundle: `build.py` runs `bog-agents.spec`,
and a blanket `*.spec` ignore rule had kept that file out of git since it was
written. It existed on the machine that wrote it, so nothing failed locally.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest
from bog_agents.git_env import hardened_git_env

REPO_ROOT = Path(__file__).resolve().parents[4]
PYINSTALLER_DIR = REPO_ROOT / "packaging" / "pyinstaller"

pytestmark = pytest.mark.skipif(
    not PYINSTALLER_DIR.is_dir(), reason="not running from a repository checkout"
)


def _build_module() -> object:
    spec = importlib.util.spec_from_file_location(
        "standalone_build", PYINSTALLER_DIR / "build.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_inputs() -> list[Path]:
    build = _build_module()
    return [PYINSTALLER_DIR / "build.py", build.SPEC, PYINSTALLER_DIR / "entry.py"]  # type: ignore[attr-defined]


def test_the_spec_the_build_script_runs_exists() -> None:
    for path in _build_inputs():
        assert path.is_file(), f"{path} is missing"


def test_the_build_inputs_are_tracked_by_git() -> None:
    git = shutil.which("git")
    if git is None or not (REPO_ROOT / ".git").exists():
        pytest.skip("needs a git checkout")
    for path in _build_inputs():
        relative = path.relative_to(REPO_ROOT).as_posix()
        result = subprocess.run(
            [git, "ls-files", "--error-unmatch", relative],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
            env=hardened_git_env(),
        )
        assert result.returncode == 0, (
            f"{relative} is not tracked by git, so a release build cannot see it"
        )


def test_the_spec_names_the_entry_script_beside_it() -> None:
    text = (PYINSTALLER_DIR / "bog-agents.spec").read_text(encoding="utf-8")
    assert '"entry.py"' in text
    assert 'ROOT_DIST = "bog-agents-cli"' in text
