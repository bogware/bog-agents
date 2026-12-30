"""Which files a project-wide `glob` looks at: git's list where there is one, a pruned walk otherwise."""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

from bog_agents.backends import _project_files
from bog_agents.backends._project_files import (
    SKIPPED_DIR_NAMES,
    git_listed_files,
    names_skipped_dir,
    pattern_targets_skipped_dir,
    project_files,
    walk_files,
)
from bog_agents.backends.filesystem import FilesystemBackend

if TYPE_CHECKING:
    from pathlib import Path

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _write(root: Path, relative: str, text: str = "x\n") -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def plain_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A directory git does not consider part of any repository.

    The test run's temp directory can sit inside a checkout, so stop git's
    upward search at the directory's parent.
    """
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return root


@pytest.fixture
def git_dir(tmp_path: Path) -> Path:
    """A fresh git repository."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


def _names(backend: FilesystemBackend, pattern: str, path: str = "/") -> list[str]:
    result = backend.glob(pattern, path)
    assert result.truncated is False
    return sorted(str(match["path"]).replace("\\", "/") for match in result.matches or [])


class TestPatternTargets:
    @pytest.mark.parametrize(
        "pattern",
        ["node_modules/react/**", "**/.venv/**/site.py", ".git/config", "src\\node_modules\\x.js", "__pycache__/*.pyc"],
    )
    def test_a_literal_skipped_directory_is_an_explicit_request(self, pattern: str) -> None:
        assert pattern_targets_skipped_dir(pattern) is True

    @pytest.mark.parametrize("pattern", ["**/*.py", "*.md", "src/**/test_*.py", "**/node_modules*/x", "{.venv,src}/**/*.py", "venv.py"])
    def test_anything_else_is_a_project_search(self, pattern: str) -> None:
        assert pattern_targets_skipped_dir(pattern) is False

    def test_path_segments(self) -> None:
        assert names_skipped_dir(("libs", ".venv", "Lib")) is True
        assert names_skipped_dir(("libs", "cli", "src")) is False

    def test_build_output_names_are_not_assumed_to_be_junk(self) -> None:
        assert not {"build", "dist", "target", "vendor"} & SKIPPED_DIR_NAMES


class TestWalkFiles:
    def test_skips_dependency_and_cache_directories(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app.py")
        _write(tmp_path, "src/pkg/mod.py")
        _write(tmp_path, ".venv/Lib/site.py")
        _write(tmp_path, "web/node_modules/react/index.js")
        _write(tmp_path, "src/__pycache__/app.cpython-312.pyc")

        assert sorted(walk_files(tmp_path)) == ["src/app.py", "src/pkg/mod.py"]

    def test_an_empty_skip_set_walks_everything(self, tmp_path: Path) -> None:
        _write(tmp_path, "src/app.py")
        _write(tmp_path, ".venv/Lib/site.py")

        assert sorted(walk_files(tmp_path, skip_dirs=frozenset())) == [".venv/Lib/site.py", "src/app.py"]

    def test_paths_are_relative_with_forward_slashes(self, tmp_path: Path) -> None:
        _write(tmp_path, "a/b/c.txt")
        _write(tmp_path, "top.txt")

        assert sorted(walk_files(tmp_path)) == ["a/b/c.txt", "top.txt"]

    def test_a_missing_directory_yields_nothing(self, tmp_path: Path) -> None:
        assert list(walk_files(tmp_path / "nope")) == []


class TestGitListing:
    def test_outside_a_repository_there_is_no_listing(self, plain_dir: Path) -> None:
        _write(plain_dir, "a.py")

        assert git_listed_files(plain_dir) is None
        paths, from_git = project_files(plain_dir)
        assert from_git is False
        assert list(paths) == ["a.py"]

    def test_git_missing_or_failing_means_no_listing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _no_git(*_args: object, **_kwargs: object) -> None:
            raise FileNotFoundError("git")

        monkeypatch.setattr(_project_files.subprocess, "run", _no_git)

        assert git_listed_files(tmp_path) is None

    def test_a_slow_git_means_no_listing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _hang(*_args: object, **_kwargs: object) -> None:
            raise subprocess.TimeoutExpired(cmd="git", timeout=5)

        monkeypatch.setattr(_project_files.subprocess, "run", _hang)

        assert git_listed_files(tmp_path) is None

    @requires_git
    def test_lists_tracked_and_untracked_but_not_ignored(self, git_dir: Path) -> None:
        _write(git_dir, ".gitignore", "out/\n*.log\n")
        _write(git_dir, "src/tracked.py")
        _write(git_dir, "src/untracked.py")
        _write(git_dir, "out/bundle.js")
        _write(git_dir, "debug.log")
        _git(git_dir, "add", ".gitignore", "src/tracked.py")

        assert sorted(git_listed_files(git_dir) or []) == [".gitignore", "src/tracked.py", "src/untracked.py"]

    @requires_git
    def test_a_subdirectory_lists_relative_to_itself(self, git_dir: Path) -> None:
        _write(git_dir, "src/pkg/mod.py")
        _write(git_dir, "docs/readme.md")

        assert git_listed_files(git_dir / "src") == ["pkg/mod.py"]

    @requires_git
    def test_a_tracked_file_deleted_then_recreated_is_listed_once(self, git_dir: Path) -> None:
        _write(git_dir, "a.py")
        _git(git_dir, "add", "a.py")
        _write(git_dir, "a.py", "changed\n")

        assert git_listed_files(git_dir) == ["a.py"]

    @requires_git
    def test_a_nested_repository_is_walked(self, git_dir: Path) -> None:
        _write(git_dir, "main.py")
        nested = git_dir / "vendor" / "lib"
        nested.mkdir(parents=True)
        _git(nested, "init", "-q")
        _write(nested, "inner.py")
        _write(nested, "node_modules/dep/index.js")

        paths, from_git = project_files(git_dir)

        assert from_git is True
        assert sorted(paths) == ["main.py", "vendor/lib/inner.py"]


class TestGlobOutsideGit:
    def test_a_project_search_skips_dependency_directories(self, plain_dir: Path) -> None:
        _write(plain_dir, "src/app.py")
        _write(plain_dir, ".venv/Lib/site-packages/dep/__init__.py")
        _write(plain_dir, "node_modules/tool/setup.py")
        backend = FilesystemBackend(root_dir=plain_dir, virtual_mode=True)

        assert _names(backend, "**/*.py") == ["/src/app.py"]

    def test_naming_the_directory_in_the_pattern_searches_it(self, plain_dir: Path) -> None:
        _write(plain_dir, "src/app.py")
        _write(plain_dir, ".venv/Lib/site-packages/dep/__init__.py")
        backend = FilesystemBackend(root_dir=plain_dir, virtual_mode=True)

        assert _names(backend, ".venv/**/*.py") == ["/.venv/Lib/site-packages/dep/__init__.py"]

    def test_naming_the_directory_as_the_path_searches_it(self, plain_dir: Path) -> None:
        _write(plain_dir, "node_modules/tool/index.js")
        _write(plain_dir, "node_modules/tool/lib/util.js")
        backend = FilesystemBackend(root_dir=plain_dir, virtual_mode=True)

        assert _names(backend, "**/*.js", "/node_modules/tool") == ["/node_modules/tool/index.js", "/node_modules/tool/lib/util.js"]

    def test_dotfiles_and_other_hidden_directories_are_still_found(self, plain_dir: Path) -> None:
        _write(plain_dir, ".github/workflows/ci.yml")
        _write(plain_dir, ".env.example")
        backend = FilesystemBackend(root_dir=plain_dir, virtual_mode=True)

        assert _names(backend, "**/*.yml") == ["/.github/workflows/ci.yml"]
        assert _names(backend, ".env*") == ["/.env.example"]

    def test_absolute_paths_without_virtual_mode(self, plain_dir: Path) -> None:
        target = _write(plain_dir, "src/app.py")
        _write(plain_dir, ".venv/x.py")
        backend = FilesystemBackend(root_dir=plain_dir, virtual_mode=False)

        result = backend.glob("**/*.py")

        assert [match["path"] for match in result.matches or []] == [str(target)]
        assert (result.matches or [])[0]["size"] == target.stat().st_size


@requires_git
class TestGlobInsideGit:
    def test_a_file_written_a_moment_ago_is_found(self, git_dir: Path) -> None:
        _write(git_dir, "src/old.py")
        _git(git_dir, "add", "src/old.py")
        backend = FilesystemBackend(root_dir=git_dir, virtual_mode=True)
        _write(git_dir, "src/brand_new.py")

        assert _names(backend, "**/*.py") == ["/src/brand_new.py", "/src/old.py"]

    def test_ignored_files_stay_out_of_a_project_search(self, git_dir: Path) -> None:
        _write(git_dir, ".gitignore", "generated/\n")
        _write(git_dir, "src/app.py")
        _write(git_dir, "generated/app_pb2.py")
        backend = FilesystemBackend(root_dir=git_dir, virtual_mode=True)

        assert _names(backend, "**/*.py") == ["/src/app.py"]

    def test_a_pattern_only_ignored_files_match_still_finds_them(self, git_dir: Path) -> None:
        _write(git_dir, ".gitignore", "dist/\n")
        _write(git_dir, "src/app.ts")
        _write(git_dir, "dist/bundle.js")
        backend = FilesystemBackend(root_dir=git_dir, virtual_mode=True)

        assert _names(backend, "**/*.js") == ["/dist/bundle.js"]
        assert _names(backend, "dist/**") == ["/dist/bundle.js"]

    def test_searching_inside_an_ignored_directory_finds_its_files(self, git_dir: Path) -> None:
        _write(git_dir, ".gitignore", "dist/\n")
        _write(git_dir, "src/app.js")
        _write(git_dir, "dist/bundle.js")
        backend = FilesystemBackend(root_dir=git_dir, virtual_mode=True)

        assert _names(backend, "*.js", "/dist") == ["/dist/bundle.js"]

    def test_a_dependency_directory_is_skipped_even_when_not_ignored(self, git_dir: Path) -> None:
        _write(git_dir, "src/app.py")
        _write(git_dir, ".venv/Lib/site.py")
        backend = FilesystemBackend(root_dir=git_dir, virtual_mode=True)

        # No .gitignore: git reports the virtualenv's files as untracked.
        assert _names(backend, "**/*.py") == ["/src/app.py"]
        assert _names(backend, ".venv/**/*.py") == ["/.venv/Lib/site.py"]

    def test_a_tracked_file_missing_from_disk_is_not_reported(self, git_dir: Path) -> None:
        gone = _write(git_dir, "src/gone.py")
        _write(git_dir, "src/here.py")
        _git(git_dir, "add", "src")
        gone.unlink()
        backend = FilesystemBackend(root_dir=git_dir, virtual_mode=True)

        assert _names(backend, "**/*.py") == ["/src/here.py"]

    def test_git_failing_falls_back_to_the_walk(self, git_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write(git_dir, "src/app.py")
        _write(git_dir, ".venv/x.py")
        backend = FilesystemBackend(root_dir=git_dir, virtual_mode=True)
        monkeypatch.setattr(_project_files, "git_listed_files", lambda *_a, **_k: None)

        assert _names(backend, "**/*.py") == ["/src/app.py"]
