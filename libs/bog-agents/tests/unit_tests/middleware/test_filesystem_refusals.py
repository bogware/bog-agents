"""A path the backend refuses comes back to the model as an error; it does not end the turn."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

import pytest
from langchain.tools import ToolRuntime

from bog_agents.backends import FilesystemBackend
from bog_agents.middleware.filesystem import FilesystemMiddleware, _refusal_as_error

if TYPE_CHECKING:
    from pathlib import Path


def _runtime() -> ToolRuntime:
    return ToolRuntime(state={"messages": [], "files": {}}, context=None, tool_call_id="call_1", store=None, stream_writer=lambda _: None, config={})


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[FilesystemMiddleware, Path, Path]:
    """A sandboxed project root with a sibling directory the agent must not reach."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "inside.txt").write_text("inside\n", encoding="utf-8")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    return FilesystemMiddleware(backend=FilesystemBackend(root_dir=root, virtual_mode=True)), root, outside


def _tool(middleware: FilesystemMiddleware, name: str) -> Any:
    return next(tool for tool in middleware.tools if tool.name == name)


def _escaping(root: Path, outside: Path, name: str = "") -> str:
    """A path the model could pass that resolves outside the root.

    On Windows that is simply an absolute path on the drive. A POSIX sandbox
    treats a leading `/` as its own root, so the way out there is a symlink
    inside the root that points elsewhere.
    """
    if sys.platform == "win32":
        return str(outside / name) if name else str(outside)
    link = root / "link"
    if not link.exists():
        link.symlink_to(outside, target_is_directory=True)
    return f"/link/{name}" if name else "/link"


def _outside_calls(root: Path, outside: Path) -> list[tuple[str, dict[str, Any]]]:
    secret = _escaping(root, outside, "secret.txt")
    return [
        ("read_file", {"file_path": secret}),
        ("ls", {"path": _escaping(root, outside)}),
        ("glob", {"pattern": "*.txt", "path": _escaping(root, outside)}),
        ("write_file", {"file_path": _escaping(root, outside, "new.txt"), "content": "x"}),
        ("edit_file", {"file_path": secret, "old_string": "secret", "new_string": "leaked"}),
    ]


TOOL_NAMES = ["read_file", "ls", "glob", "write_file", "edit_file"]


@pytest.mark.parametrize("name", TOOL_NAMES)
def test_a_path_outside_the_root_is_an_error_the_model_can_read(sandbox: tuple[FilesystemMiddleware, Path, Path], name: str) -> None:
    middleware, root, outside = sandbox
    arguments = dict(_outside_calls(root, outside))[name]

    result = _tool(middleware, name).invoke({**arguments, "runtime": _runtime()})

    assert isinstance(result, str)
    assert result.startswith("Error: ")
    assert "outside the agent's root directory" in result


@pytest.mark.parametrize("name", TOOL_NAMES)
async def test_the_async_tools_behave_the_same(sandbox: tuple[FilesystemMiddleware, Path, Path], name: str) -> None:
    middleware, root, outside = sandbox
    arguments = dict(_outside_calls(root, outside))[name]

    result = await _tool(middleware, name).ainvoke({**arguments, "runtime": _runtime()})

    assert isinstance(result, str)
    assert result.startswith("Error: ")


def test_nothing_outside_the_root_is_read_or_changed(sandbox: tuple[FilesystemMiddleware, Path, Path]) -> None:
    middleware, root, outside = sandbox

    results = [str(_tool(middleware, name).invoke({**arguments, "runtime": _runtime()})) for name, arguments in _outside_calls(root, outside)]

    assert not any("secret\n" in result for result in results)
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret\n"
    assert sorted(path.name for path in outside.iterdir()) == ["secret.txt"]


def test_climbing_out_of_the_root_is_an_error_too(sandbox: tuple[FilesystemMiddleware, Path, Path]) -> None:
    middleware, _, _ = sandbox

    result = _tool(middleware, "read_file").invoke({"file_path": "../elsewhere/secret.txt", "runtime": _runtime()})

    assert str(result).startswith("Error: ")
    assert "secret\n" not in str(result)


def test_paths_inside_the_root_are_unaffected(sandbox: tuple[FilesystemMiddleware, Path, Path]) -> None:
    middleware, _, _ = sandbox

    assert "inside" in str(_tool(middleware, "read_file").invoke({"file_path": "/inside.txt", "runtime": _runtime()}))
    assert "inside.txt" in str(_tool(middleware, "ls").invoke({"path": "/", "runtime": _runtime()}))


def test_the_wrapper_keeps_the_signature_the_tool_schema_is_built_from() -> None:
    import inspect

    def sample(file_path: str, limit: int = 10) -> str:
        return f"{file_path}:{limit}"

    async def asample(file_path: str, limit: int = 10) -> str:
        return f"{file_path}:{limit}"

    assert inspect.signature(_refusal_as_error(sample)) == inspect.signature(sample)
    assert inspect.signature(_refusal_as_error(asample)) == inspect.signature(asample)
    assert inspect.iscoroutinefunction(_refusal_as_error(asample))
    assert not inspect.iscoroutinefunction(_refusal_as_error(sample))


def test_only_refusals_are_converted() -> None:
    def broken(file_path: str) -> str:
        raise RuntimeError(file_path)

    with pytest.raises(RuntimeError):
        _refusal_as_error(broken)("x")
