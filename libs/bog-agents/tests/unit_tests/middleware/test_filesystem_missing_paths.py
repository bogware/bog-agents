"""`ls`, `glob` and `grep` tell a path that is not there from one that is merely empty."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langchain.tools import ToolRuntime

from bog_agents.backends import CompositeBackend, FilesystemBackend
from bog_agents.backends.protocol import LsResult
from bog_agents.middleware.filesystem import (
    FilesystemMiddleware,
    FilesystemPermission,
    _empty_result_error,
    _kind_from_parent_listing,
    _parent_of,
)


def _runtime() -> ToolRuntime:
    return ToolRuntime(
        state={"messages": [], "files": {}},
        context=None,
        config={},
        stream_writer=lambda _chunk: None,
        tool_call_id="call-1",
        store=None,
    )


def _text(result: Any) -> str:
    return str(getattr(result, "content", result))


class _Tools:
    """The file tools of one middleware, callable both ways."""

    def __init__(self, backend: Any, **kwargs: Any) -> None:
        self._tools = {tool.name: tool for tool in FilesystemMiddleware(backend=backend, **kwargs).tools}

    def sync(self, name: str, **args: Any) -> str:
        return _text(self._tools[name].func(runtime=_runtime(), **args))

    async def run(self, name: str, **args: Any) -> str:
        """Call the tool both ways and insist they agree."""
        sync = self.sync(name, **args)
        assert _text(await self._tools[name].coroutine(runtime=_runtime(), **args)) == sync
        return sync


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hello')  # TODO\n", encoding="utf-8")
    (tmp_path / "empty").mkdir()
    return tmp_path


@pytest.fixture
def tools(project: Path) -> _Tools:
    return _Tools(FilesystemBackend(root_dir=str(project), virtual_mode=True))


class TestLs:
    async def test_a_missing_directory_is_an_error_not_an_empty_list(self, tools: _Tools) -> None:
        result = await tools.run("ls", path="/nope")

        assert result == "Error: '/nope' does not exist. List its parent directory with ls('/') to see what is there."

    async def test_the_hint_names_the_nearest_parent(self, tools: _Tools) -> None:
        assert "ls('/src')" in await tools.run("ls", path="/src/missing")

    async def test_a_file_is_not_a_directory(self, tools: _Tools) -> None:
        assert await tools.run("ls", path="/src/app.py") == "Error: '/src/app.py' is a file, not a directory. Use read_file to read it."

    async def test_an_empty_directory_is_still_an_empty_list(self, tools: _Tools) -> None:
        assert await tools.run("ls", path="/empty") == "[]"
        assert await tools.run("ls", path="/empty/") == "[]"

    async def test_a_listing_with_entries_is_unchanged(self, tools: _Tools) -> None:
        assert await tools.run("ls", path="/src") == "['/src/app.py']"

    async def test_an_empty_root_is_an_empty_list(self, tmp_path: Path) -> None:
        bare = _Tools(FilesystemBackend(root_dir=str(tmp_path), virtual_mode=True))

        assert await bare.run("ls", path="/") == "[]"


class TestGrep:
    async def test_a_missing_search_path_is_an_error_not_no_matches(self, tools: _Tools) -> None:
        result = await tools.run("grep", pattern="TODO", path="/nope")

        assert result.startswith("Error: '/nope' does not exist.")

    async def test_no_hits_in_a_real_directory_is_still_no_matches(self, tools: _Tools) -> None:
        assert await tools.run("grep", pattern="ZZZ", path="/src") == "No matches found"
        assert await tools.run("grep", pattern="ZZZ") == "No matches found"

    async def test_a_file_is_a_valid_search_path(self, tools: _Tools) -> None:
        assert await tools.run("grep", pattern="ZZZ", path="/src/app.py") == "No matches found"
        assert await tools.run("grep", pattern="TODO", path="/src/app.py") == "/src/app.py"


class TestGlob:
    async def test_a_missing_base_directory_is_an_error_not_an_empty_list(self, tools: _Tools) -> None:
        assert (await tools.run("glob", pattern="*.py", path="/nope")).startswith("Error: '/nope' does not exist.")

    async def test_a_file_as_the_base_is_named(self, tools: _Tools) -> None:
        result = await tools.run("glob", pattern="*.py", path="/src/app.py")

        assert result == "Error: '/src/app.py' is a file, not a directory. Pass a directory as the glob path."

    async def test_no_hits_in_a_real_directory_is_still_an_empty_list(self, tools: _Tools) -> None:
        assert await tools.run("glob", pattern="*.md", path="/src") == "[]"
        assert await tools.run("glob", pattern="*.zzz") == "[]"


class TestOtherBackends:
    async def test_real_absolute_paths(self, project: Path) -> None:
        real = _Tools(FilesystemBackend(root_dir=str(project), virtual_mode=False))
        missing = (project / "nope").as_posix()

        assert (await real.run("ls", path=missing)).startswith(f"Error: '{missing}' does not exist.")
        assert await real.run("ls", path=(project / "empty").as_posix()) == "[]"

    async def test_an_empty_route_of_a_composite_backend_exists(self, project: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
        results = tmp_path_factory.mktemp("results")
        composite = _Tools(
            CompositeBackend(
                default=FilesystemBackend(root_dir=str(project), virtual_mode=True),
                routes={"/large_tool_results/": FilesystemBackend(root_dir=str(results), virtual_mode=True)},
            )
        )

        assert await composite.run("ls", path="/large_tool_results") == "[]"
        assert await composite.run("grep", pattern="x", path="/large_tool_results") == "No matches found"
        assert "ls('/large_tool_results')" in await composite.run("ls", path="/large_tool_results/gone")
        assert (await composite.run("ls", path="/nope")).startswith("Error: '/nope' does not exist.")


class TestTheProbeNeverMakesThingsWorse:
    async def test_a_denied_path_is_refused_before_anything_is_probed(self, project: Path) -> None:
        guarded = _Tools(
            FilesystemBackend(root_dir=str(project), virtual_mode=True),
            _permissions=[FilesystemPermission(operations=["read"], paths=["/secret/**", "/secret"], mode="deny")],
        )

        assert await guarded.run("ls", path="/secret") == "Error: permission denied for read on /secret"

    def test_a_failing_parent_listing_leaves_the_result_alone(self, project: Path) -> None:
        class _FlakyBackend(FilesystemBackend):
            def ls(self, path: str) -> LsResult:
                if path == "/":
                    msg = "listing the root failed"
                    raise OSError(msg)
                return super().ls(path)

        flaky = _Tools(_FlakyBackend(root_dir=str(project), virtual_mode=True))

        assert flaky.sync("ls", path="/nope") == "[]"
        assert flaky.sync("grep", pattern="TODO", path="/nope") == "No matches found"

    def test_a_listing_that_reports_an_error_is_unknown(self) -> None:
        assert _kind_from_parent_listing("/a", LsResult(error="backend offline")) == "unknown"
        assert _empty_result_error("ls", "/a", "unknown") is None


class TestClassification:
    @pytest.mark.parametrize(
        ("path", "parent"),
        [("/src/app.py", "/src"), ("/src/", "/"), ("/src", "/"), ("C:\\proj\\src", "C:/proj"), ("/a/b/c/", "/a/b")],
    )
    def test_parent(self, path: str, parent: str) -> None:
        assert _parent_of(path) == parent

    def test_entries_are_matched_whatever_their_slashes(self) -> None:
        listing = LsResult(entries=[{"path": "C:\\proj\\src\\", "is_dir": True}, {"path": "C:\\proj\\a.py", "is_dir": False}])

        assert _kind_from_parent_listing("C:/proj/src", listing) == "dir"
        assert _kind_from_parent_listing("C:/proj/a.py", listing) == "file"
        assert _kind_from_parent_listing("C:/proj/gone", listing) == "missing"

    def test_a_case_insensitive_match_counts_as_present(self) -> None:
        """On Windows and macOS `/Empty` and `/empty` are the same directory."""
        listing = LsResult(entries=[{"path": "/empty/", "is_dir": True}])

        assert _kind_from_parent_listing("/EMPTY", listing) == "dir"

    def test_only_a_missing_path_is_an_error_for_grep(self) -> None:
        assert _empty_result_error("grep", "/a.py", "file") is None
        assert _empty_result_error("grep", "/a", "dir") is None
        assert _empty_result_error("grep", "/a", "missing") is not None
