"""A file missing under a routed prefix is reported with the path that was asked for."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bog_agents.backends import CompositeBackend, FilesystemBackend

if TYPE_CHECKING:
    from pathlib import Path


class TestRoutedMiss:
    @staticmethod
    def _backend(tmp_path: Path) -> CompositeBackend:
        project = tmp_path / "project"
        results = tmp_path / "results"
        project.mkdir()
        results.mkdir()
        (results / "result-3ac6b6cd").write_text("line one\nline two\n", encoding="utf-8")
        return CompositeBackend(
            default=FilesystemBackend(root_dir=project, virtual_mode=True),
            routes={"/large_tool_results/": FilesystemBackend(root_dir=results, virtual_mode=True)},
        )

    def test_a_mistyped_name_is_reported_with_the_path_that_was_asked_for(self, tmp_path: Path) -> None:
        result = self._backend(tmp_path).read("/large_tool_results/result-3ac6b8cd")

        assert result.startswith("Error: File '/large_tool_results/result-3ac6b8cd' not found")

    def test_the_error_lists_what_is_there(self, tmp_path: Path) -> None:
        result = self._backend(tmp_path).read("/large_tool_results/result-3ac6b8cd")

        assert result.endswith("Files there: /large_tool_results/result-3ac6b6cd")

    async def test_the_async_read_reports_the_same(self, tmp_path: Path) -> None:
        backend = self._backend(tmp_path)

        assert await backend.aread("/large_tool_results/nope") == backend.read("/large_tool_results/nope")

    def test_a_file_that_exists_is_read_normally(self, tmp_path: Path) -> None:
        assert "line two" in self._backend(tmp_path).read("/large_tool_results/result-3ac6b6cd")

    def test_a_miss_in_the_project_itself_is_unchanged(self, tmp_path: Path) -> None:
        assert self._backend(tmp_path).read("/missing.txt") == "Error: File '/missing.txt' not found"
