"""Wiring: Ollama's served window reaches the model profile, and the agent builder fits to it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from bog_agents_cli import config as cli_config, local_runtime
from bog_agents_cli.local_runtime import OllamaModelInfo

if TYPE_CHECKING:
    from pathlib import Path


def _ollama_model(
    *, num_ctx: int | None = None, profile: dict[str, Any] | None = None
) -> Any:  # noqa: ANN401 - a ChatOllama stand-in
    return SimpleNamespace(num_ctx=num_ctx, base_url=None, profile=profile)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Make `/api/show` report a 16,384-token served window; records `(model, base_url)` asked."""
    asked: list[tuple[str, str]] = []

    def _show(
        model: str, base_url: str | None = None, **_kwargs: object
    ) -> OllamaModelInfo:
        asked.append((model, base_url or ""))
        return OllamaModelInfo(
            serving_context=16_384,
            max_context=262_144,
            capabilities=("completion", "tools"),
        )

    monkeypatch.setattr(local_runtime, "fetch_ollama_show", _show)
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    return asked


class TestServedWindow:
    def test_the_served_window_becomes_the_context_limit(
        self, served: list[tuple[str, str]]
    ) -> None:
        model = _ollama_model()

        cli_config._apply_served_window(model, "ollama", "qwen3-coder:30b")

        assert model.profile == {"max_input_tokens": 16_384}
        assert served == [("qwen3-coder:30b", "http://127.0.0.1:11434")]

    def test_a_request_num_ctx_is_the_window(
        self, served: list[tuple[str, str]]
    ) -> None:
        model = _ollama_model(num_ctx=32_768)

        cli_config._apply_served_window(model, "ollama", "qwen3-coder:30b")

        assert model.profile == {"max_input_tokens": 32_768}

    def test_a_smaller_configured_limit_stands(
        self, served: list[tuple[str, str]]
    ) -> None:
        model = _ollama_model(
            num_ctx=32_768, profile={"max_input_tokens": 28_672, "tool_calling": True}
        )

        cli_config._apply_served_window(model, "ollama", "qwen3-coder:30b")

        assert model.profile == {"max_input_tokens": 28_672, "tool_calling": True}

    def test_a_configured_limit_the_server_cannot_honour_is_lowered(
        self, served: list[tuple[str, str]], caplog: pytest.LogCaptureFixture
    ) -> None:
        model = _ollama_model(
            profile={"max_input_tokens": 131_072, "tool_calling": True}
        )

        with caplog.at_level("WARNING"):
            cli_config._apply_served_window(model, "ollama", "qwen3-coder:30b")

        assert model.profile == {"max_input_tokens": 16_384, "tool_calling": True}
        assert "larger than the 16384-token window" in caplog.text

    def test_other_providers_are_not_asked(self, served: list[tuple[str, str]]) -> None:
        model = _ollama_model()

        cli_config._apply_served_window(model, "openai", "gpt-5")

        assert model.profile is None
        assert served == []

    def test_an_unreachable_server_leaves_the_profile_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(local_runtime, "fetch_ollama_show", lambda *_a, **_k: None)
        model = _ollama_model()

        cli_config._apply_served_window(model, "ollama", "qwen3-coder:30b")

        assert model.profile is None

    def test_a_discovery_crash_never_blocks_model_creation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*_args: object, **_kwargs: object) -> None:
            msg = "boom"
            raise RuntimeError(msg)

        monkeypatch.setattr(local_runtime, "fetch_ollama_show", _boom)
        model = _ollama_model(num_ctx=8_192)

        cli_config._apply_served_window(model, "ollama", "qwen3-coder:30b")

        assert model.profile is None

    def test_the_configured_host_is_asked(
        self, served: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OLLAMA_HOST", "gpu-box:11434")

        cli_config._apply_served_window(_ollama_model(), "ollama", "m")

        assert served == [("m", "http://gpu-box:11434")]


class TestAgentFitsTheWindow:
    """`create_cli_agent` shrinks the harness when the model's window is small."""

    @staticmethod
    def _audit(
        tmp_path: Path, window: int | None, *, harness_profile: str | None = None
    ) -> Any:  # noqa: ANN401 - TokenAudit
        from bog_agents.token_audit import audit_agent

        from bog_agents_cli.agent import create_cli_agent

        def _build(model: Any) -> Any:  # noqa: ANN401 - the recording model / compiled graph
            if window is not None:
                model.profile = {"max_input_tokens": window}
            return create_cli_agent(
                model=model,
                assistant_id="agent",
                auto_approve=True,
                cwd=tmp_path,
                harness_profile=harness_profile,
            )

        return audit_agent(_build, method="approx")

    def test_a_roomy_window_builds_the_default_harness(self, tmp_path: Path) -> None:
        names = {tool.name for tool in self._audit(tmp_path, 200_000).tools}

        assert "write_todos" in names
        assert "tool_search" not in names

    def test_a_small_window_builds_the_lean_harness(self, tmp_path: Path) -> None:
        small = self._audit(tmp_path, 16_384)
        roomy = self._audit(tmp_path, 200_000)
        names = {tool.name for tool in small.tools}

        assert {"tool_search", "select", "read_file"} <= names
        assert "write_todos" not in names
        assert small.per_turn_overhead < roomy.per_turn_overhead

    def test_an_unknown_window_changes_nothing(self, tmp_path: Path) -> None:
        assert "write_todos" in {
            tool.name for tool in self._audit(tmp_path, None).tools
        }

    def _tool_result_limits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window: int | None
    ) -> set[int | None]:
        """The tool-result limit of every filesystem middleware in the built agent."""
        from bog_agents import graph as graph_module
        from bog_agents.middleware.filesystem import FilesystemMiddleware

        seen: list[int | None] = []
        original = graph_module._validate_middleware_ordering

        def _spy(middleware_list: list[Any]) -> None:
            seen.extend(
                m._tool_token_limit_before_evict
                for m in middleware_list
                if isinstance(m, FilesystemMiddleware)
            )
            return original(middleware_list)

        monkeypatch.setattr(graph_module, "_validate_middleware_ordering", _spy)
        self._audit(tmp_path, window)
        assert seen
        return set(seen)

    def test_a_small_window_lowers_the_tool_result_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._tool_result_limits(tmp_path, monkeypatch, 32_768) == {6_553}

    def test_a_roomy_window_keeps_the_tool_result_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._tool_result_limits(tmp_path, monkeypatch, 200_000) == {20_000}

    def test_an_unknown_window_keeps_the_tool_result_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._tool_result_limits(tmp_path, monkeypatch, None) == {20_000}

    def test_instruction_files_are_cut_to_the_window_budget(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".git").mkdir()
        (tmp_path / "AGENTS.md").write_text(
            "\n".join(f"Project rule number {i:05d}." for i in range(4_000)),
            encoding="utf-8",
        )

        def _memory_tokens(window: int) -> int:
            audit = self._audit(tmp_path, window)
            return next(
                m.prompt_tokens
                for m in audit.middleware
                if m.name == "MemoryMiddleware"
            )

        roomy, small = _memory_tokens(200_000), _memory_tokens(16_384)

        # ~100K characters of rules: a roomy model gets the per-file cap
        # (64 KiB), a 16K-window model a quarter of its window (~16K characters).
        assert roomy > 10_000
        assert 0 < small < roomy // 3
