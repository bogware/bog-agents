"""Tool results sized to the model's window: both ends of long output kept, and a limit that can be lowered."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

import pytest
from langchain.tools import ToolRuntime

from bog_agents import FeatureConfig, create_agent, graph as graph_module
from bog_agents.backends import FilesystemBackend, LocalShellBackend
from bog_agents.backends.utils import TOOL_RESULT_TOKEN_LIMIT, TRUNCATION_GUIDANCE, truncate_if_too_long, truncate_middle
from bog_agents.middleware.filesystem import FilesystemMiddleware

if TYPE_CHECKING:
    from pathlib import Path


_NOISY_SCRIPT = """\
import sys
for i in range(1, 2001):
    print(f'progress {i:05d}')
print('FAILED tests/test_x.py::test_y')
sys.stderr.write('AssertionError: boom\\n')
sys.exit(3)
"""


class TestTruncateMiddle:
    def test_text_within_the_limit_is_untouched(self) -> None:
        assert truncate_middle("short", 100) == ("short", False)
        assert truncate_middle("x" * 100, 100) == ("x" * 100, False)

    def test_a_limit_of_zero_disables_truncation(self) -> None:
        assert truncate_middle("x" * 500, 0) == ("x" * 500, False)

    def test_both_ends_survive_and_the_end_gets_most_of_the_budget(self) -> None:
        lines = [f"line {i:04d}" for i in range(1, 1001)]
        text = "\n".join(lines)

        cut, truncated = truncate_middle(text, 1_000)

        assert truncated is True
        assert cut.startswith("line 0001\n")
        assert cut.endswith("line 1000")
        head, _, tail = cut.partition("characters omitted from the middle of the output")
        assert len(tail) > 2 * len(head)

    def test_the_marker_counts_what_was_left_out(self) -> None:
        text = "\n".join(f"line {i:04d}" for i in range(1, 1001))

        cut, _ = truncate_middle(text, 1_000)

        head, _, rest = cut.partition("\n... [")
        omitted, _, rest = rest.partition(" characters omitted from the middle of the output] ...\n\n")
        # `head` keeps its own trailing newline; the one consumed by the split belongs to the marker.
        assert len(head) + int(omitted.replace(",", "")) + len(rest) == len(text)

    def test_cuts_land_on_line_boundaries(self) -> None:
        text = "\n".join(f"line {i:04d}" for i in range(1, 1001))

        cut, _ = truncate_middle(text, 1_000)

        kept = [line for line in cut.splitlines() if line.startswith("line")]
        assert all(len(line) == len("line 0001") for line in kept)

    def test_one_enormous_line_is_still_cut(self) -> None:
        cut, truncated = truncate_middle("a" * 300 + "b" * 700, 100)

        assert truncated is True
        assert cut.startswith("a" * 30)
        assert cut.endswith("b" * 70)
        assert "[900 characters omitted" in cut


class TestListLimit:
    def test_the_default_limit_is_unchanged(self) -> None:
        paths = ["x" * 100] * (TOOL_RESULT_TOKEN_LIMIT * 4 // 100)

        assert truncate_if_too_long(paths) == paths
        assert truncate_if_too_long([*paths, "y"])[-1] == TRUNCATION_GUIDANCE

    def test_a_lower_limit_cuts_sooner(self) -> None:
        paths = [f"/src/file_{i:04d}.py" for i in range(1_000)]

        cut = truncate_if_too_long(paths, token_limit=1_000)

        assert cut[-1] == TRUNCATION_GUIDANCE
        assert sum(len(path) for path in cut[:-1]) <= 1_000 * 4
        assert cut[0] == paths[0]

    def test_a_higher_limit_never_raises_the_default(self) -> None:
        text = "x" * (TOOL_RESULT_TOKEN_LIMIT * 4 + 10)

        assert truncate_if_too_long(text, token_limit=TOOL_RESULT_TOKEN_LIMIT * 10) == truncate_if_too_long(text)

    @pytest.mark.parametrize("limit", [None, 0, -5])
    def test_no_usable_limit_means_the_default(self, limit: int | None) -> None:
        text = "x" * 1_000

        assert truncate_if_too_long(text, token_limit=limit) == text


class TestShellOutput:
    def test_a_long_run_keeps_its_last_lines_and_stderr(self, tmp_path: Path) -> None:
        script = tmp_path / "noisy.py"
        script.write_text(_NOISY_SCRIPT, encoding="utf-8")
        backend = LocalShellBackend(root_dir=tmp_path, max_output_bytes=2_000, inherit_env=True)

        result = backend.execute(f'"{sys.executable}" "{script}"')

        assert result.truncated is True
        assert result.exit_code == 3
        assert "progress 00001" in result.output
        assert "progress 01000" not in result.output
        assert "FAILED tests/test_x.py::test_y" in result.output
        assert "[stderr] AssertionError: boom" in result.output
        assert "characters omitted from the middle of the output" in result.output

    def test_output_within_the_cap_is_untouched(self, tmp_path: Path) -> None:
        backend = LocalShellBackend(root_dir=tmp_path, max_output_bytes=2_000, inherit_env=True)

        result = backend.execute(f'"{sys.executable}" -c "print(42)"')

        assert result.truncated is False
        assert result.output.strip() == "42"


def _runtime() -> ToolRuntime:
    return ToolRuntime(state={"messages": [], "files": {}}, context=None, tool_call_id="", store=None, stream_writer=lambda _: None, config={})


class TestFilesystemToolsFollowTheLimit:
    @staticmethod
    def _project(tmp_path: Path) -> FilesystemBackend:
        for i in range(400):
            (tmp_path / f"module_{i:04d}.py").write_text("needle = 1\n", encoding="utf-8")
        return FilesystemBackend(root_dir=tmp_path, virtual_mode=True)

    def _call(self, middleware: FilesystemMiddleware, name: str, **arguments: Any) -> str:
        tool = next(tool for tool in middleware.tools if tool.name == name)
        return str(tool.invoke({**arguments, "runtime": _runtime()}))

    def test_a_listing_that_fits_the_default_is_returned_whole(self, tmp_path: Path) -> None:
        middleware = FilesystemMiddleware(backend=self._project(tmp_path))

        listing = self._call(middleware, "glob", pattern="*.py")

        assert "module_0399.py" in listing
        assert TRUNCATION_GUIDANCE not in listing

    @pytest.mark.parametrize(("tool", "arguments"), [("glob", {"pattern": "*.py"}), ("ls", {"path": "/"}), ("grep", {"pattern": "needle"})])
    def test_a_small_limit_cuts_the_listing(self, tmp_path: Path, tool: str, arguments: dict[str, Any]) -> None:
        middleware = FilesystemMiddleware(backend=self._project(tmp_path), tool_token_limit_before_evict=500)

        listing = self._call(middleware, tool, **arguments)

        assert TRUNCATION_GUIDANCE in listing
        assert "module_0000.py" in listing
        assert "module_0399.py" not in listing
        # The limit counts the entries themselves; rendering adds quotes and separators.
        assert len(listing) < 500 * 4 * 1.5


class TestFeatureConfigReachesTheMiddleware:
    @staticmethod
    def _limits(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> set[int | None]:
        seen: list[int | None] = []
        original = graph_module._validate_middleware_ordering

        def _spy(middleware_list: list[Any]) -> None:
            seen.extend(m._tool_token_limit_before_evict for m in middleware_list if isinstance(m, FilesystemMiddleware))
            return original(middleware_list)

        monkeypatch.setattr(graph_module, "_validate_middleware_ordering", _spy)
        create_agent(model="claude-sonnet-4-20250514", **kwargs)
        assert seen
        return set(seen)

    def test_unset_keeps_the_middleware_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._limits(monkeypatch) == {TOOL_RESULT_TOKEN_LIMIT}

    def test_a_limit_is_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._limits(monkeypatch, config=FeatureConfig(tool_result_token_limit=6_500)) == {6_500}

    def test_a_nonsense_limit_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._limits(monkeypatch, config=FeatureConfig(tool_result_token_limit=0)) == {TOOL_RESULT_TOKEN_LIMIT}
