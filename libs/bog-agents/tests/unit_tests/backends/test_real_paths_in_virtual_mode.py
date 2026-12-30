"""A real absolute path inside a sandboxed root names the same file as its `/`-rooted form."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from bog_agents.backends import FilesystemBackend

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = (tmp_path / "project").resolve()
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("answer = 42\n", encoding="utf-8")
    return root


def test_a_real_path_reads_the_file_it_names(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    by_real_path = backend.read(str(project / "src" / "app.py"))

    assert "answer = 42" in by_real_path
    assert by_real_path == backend.read("/src/app.py")


def test_a_real_path_writes_where_it_says(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    result = backend.write(str(project / "docs" / "notes.md"), "hello\n")

    assert result.error is None
    assert (project / "docs" / "notes.md").read_text(encoding="utf-8") == "hello\n"
    # No stray copy of the absolute path was created inside the project.
    assert sorted(path.name for path in project.iterdir()) == ["docs", "src"]


def test_a_real_path_overwrites_the_file_it_names(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    result = backend.write(str(project / "src" / "app.py"), "answer = 7\n")

    assert result.error is None
    assert (project / "src" / "app.py").read_text(encoding="utf-8") == "answer = 7\n"
    assert sorted(path.name for path in project.iterdir()) == ["src"]


def test_a_real_path_deletes_the_file_it_names(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    result = backend.delete(str(project / "src" / "app.py"))

    assert result.error is None
    assert not (project / "src" / "app.py").exists()


def test_validation_and_action_agree_on_the_path(project: Path) -> None:
    """`write` and `delete` validate with one function and act on another."""
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    for path in (str(project / "docs" / "notes.md"), "/docs/notes.md", "docs/notes.md", str(project)):
        assert backend._physical_base(path).resolve() == backend._resolve_path(path)


def test_a_real_path_edits_the_file_it_names(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    result = backend.edit(str(project / "src" / "app.py"), "42", "43")

    assert result.error is None
    assert (project / "src" / "app.py").read_text(encoding="utf-8") == "answer = 43\n"


def test_a_real_path_works_as_a_search_root(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    listed = [entry["path"] for entry in backend.ls(str(project / "src")).entries or []]
    found = [match["path"] for match in backend.glob("*.py", str(project / "src")).matches or []]

    assert listed == ["/src/app.py"]
    assert found == ["/src/app.py"]


def test_the_root_itself_is_slash(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    assert backend._virtual_path_for_real(str(project)) == "/"
    assert backend._resolve_path(str(project)) == project


@pytest.mark.parametrize("path", ["/src/app.py", "src/app.py", "/", "", "/missing/file.txt"])
def test_virtual_and_relative_paths_are_left_alone(project: Path, path: str) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    assert backend._virtual_path_for_real(path) == path


def test_a_real_path_outside_the_root_is_not_let_in(project: Path) -> None:
    outside = project.parent / "elsewhere"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    if sys.platform == "win32":
        with pytest.raises(ValueError, match="outside the agent's root directory"):
            backend.read(str(outside / "secret.txt"))
    else:
        # A POSIX absolute path that is not under the root is a virtual path, as before.
        assert "not found" in backend.read(str(outside / "secret.txt"))


def test_climbing_out_through_a_real_path_is_still_refused(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=True)

    with pytest.raises(ValueError, match="Path traversal not allowed"):
        backend.read(str(project / ".." / "elsewhere" / "secret.txt"))


def test_unsandboxed_mode_is_unchanged(project: Path) -> None:
    backend = FilesystemBackend(root_dir=project, virtual_mode=False)

    assert "answer = 42" in backend.read(str(project / "src" / "app.py"))


@pytest.mark.skipif(sys.platform == "win32", reason="a drive-letter path can never be a virtual path")
class TestRootNameAlsoExistsInside:
    """A root such as `/app` that holds a directory `app`: `/app/x.py` is a valid virtual path."""

    @staticmethod
    def _shadowed(project: Path) -> tuple[FilesystemBackend, str]:
        first = project.parts[1]
        (project / first).mkdir()
        (project / first / "inner.py").write_text("inner = True\n", encoding="utf-8")
        return FilesystemBackend(root_dir=project, virtual_mode=True), first

    def test_the_virtual_path_keeps_its_meaning(self, project: Path) -> None:
        backend, first = self._shadowed(project)

        assert "inner = True" in backend.read(f"/{first}/inner.py")

    def test_a_new_file_under_the_inner_directory_lands_there(self, project: Path) -> None:
        backend, first = self._shadowed(project)

        assert backend.write(f"/{first}/new.py", "x = 1\n").error is None

        assert (project / first / "new.py").exists()
