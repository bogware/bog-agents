"""Local runtime sizing: what Ollama reports, the effective window, and the fit plan."""

from __future__ import annotations

import io
import json
from typing import Any
from urllib.error import URLError

import pytest

from bog_agents_cli.local_runtime import (
    LEAN_PROFILE,
    LEAN_WINDOW_MAX,
    MEMORY_WINDOW_SHARE,
    MIN_USABLE_WINDOW,
    ContextWindow,
    OllamaModelInfo,
    fetch_ollama_show,
    parse_ollama_show,
    plan_fit,
    resolve_ollama_window,
)

# Shape of a real `/api/show` answer from Ollama 0.40 (trimmed).
_SHOW_QWEN3_CODER = {
    "parameters": 'temperature                    0.7\nstop                           "<|im_start|>"\nstop                           "<|im_end|>"',
    "model_info": {
        "general.architecture": "qwen3moe",
        "qwen3moe.context_length": 262144,
    },
    "capabilities": ["completion", "tools"],
    "serving_context_length": 16384,
}


def _opener(payload: Any, seen: list[Any] | None = None) -> Any:  # noqa: ANN401 - arbitrary JSON
    def _open(request: Any, timeout: float = 0) -> io.BytesIO:  # noqa: ANN401 - urlopen's signature
        if seen is not None:
            seen.append(request)
        return io.BytesIO(json.dumps(payload).encode("utf-8"))

    return _open


class TestParseShow:
    def test_reads_serving_window_trained_maximum_and_capabilities(self) -> None:
        info = parse_ollama_show(_SHOW_QWEN3_CODER)

        assert info == OllamaModelInfo(
            serving_context=16384,
            max_context=262144,
            modelfile_num_ctx=None,
            capabilities=("completion", "tools"),
        )
        assert info.supports_tools is True

    def test_reads_num_ctx_from_the_modelfile_parameters(self) -> None:
        info = parse_ollama_show(
            {
                **_SHOW_QWEN3_CODER,
                "parameters": "temperature 0.7\nnum_ctx                        32768\n",
            }
        )

        assert info.modelfile_num_ctx == 32768

    def test_a_model_without_a_tool_template_reports_no_tool_support(self) -> None:
        assert (
            parse_ollama_show({"capabilities": ["completion"]}).supports_tools is False
        )

    def test_an_older_server_reports_nothing_and_tool_support_is_unknown(self) -> None:
        info = parse_ollama_show({"modelfile": "FROM x"})

        assert info == OllamaModelInfo()
        assert info.supports_tools is None

    def test_context_length_is_found_without_the_architecture_key(self) -> None:
        assert (
            parse_ollama_show(
                {"model_info": {"llama.context_length": 8192}}
            ).max_context
            == 8192
        )

    @pytest.mark.parametrize("bad", [True, -1, 0, "big", None, 1.5])
    def test_nonsense_sizes_are_ignored(self, bad: object) -> None:
        assert (
            parse_ollama_show({"serving_context_length": bad}).serving_context is None
        )


class TestFetchShow:
    def test_posts_the_model_name_to_api_show(self) -> None:
        seen: list[Any] = []

        info = fetch_ollama_show(
            "qwen3-coder:30b",
            "http://box:11434/",
            opener=_opener(_SHOW_QWEN3_CODER, seen),
        )

        assert info is not None
        assert info.serving_context == 16384
        assert seen[0].full_url == "http://box:11434/api/show"
        assert seen[0].get_method() == "POST"
        assert json.loads(seen[0].data) == {"model": "qwen3-coder:30b"}

    def test_defaults_to_the_local_daemon(self) -> None:
        seen: list[Any] = []

        fetch_ollama_show("m", opener=_opener({}, seen))

        assert seen[0].full_url == "http://127.0.0.1:11434/api/show"

    def test_an_unreachable_server_is_unknown_not_an_error(self) -> None:
        def _refuse(*_args: object, **_kwargs: object) -> None:
            raise URLError("connection refused")

        assert fetch_ollama_show("m", opener=_refuse) is None

    def test_an_unexpected_body_is_unknown(self) -> None:
        assert fetch_ollama_show("m", opener=_opener(["not", "an", "object"])) is None


class TestResolveWindow:
    def test_a_request_num_ctx_wins(self) -> None:
        info = parse_ollama_show(_SHOW_QWEN3_CODER)

        assert resolve_ollama_window(info, num_ctx=32768) == ContextWindow(
            32768, "num_ctx", 262144
        )

    def test_modelfile_num_ctx_beats_the_server_default(self) -> None:
        info = OllamaModelInfo(
            serving_context=16384, max_context=131072, modelfile_num_ctx=8192
        )

        assert resolve_ollama_window(info) == ContextWindow(8192, "modelfile", 131072)

    def test_the_server_default_is_used_when_nothing_is_configured(self) -> None:
        info = parse_ollama_show(_SHOW_QWEN3_CODER)

        assert resolve_ollama_window(info) == ContextWindow(
            16384, "server-default", 262144
        )

    def test_a_num_ctx_above_the_trained_maximum_is_clamped(self) -> None:
        info = OllamaModelInfo(serving_context=16384, max_context=40960)

        assert resolve_ollama_window(info, num_ctx=131072) == ContextWindow(
            40960, "model-max", 40960
        )

    def test_num_ctx_is_trusted_when_the_server_cannot_be_asked(self) -> None:
        assert resolve_ollama_window(None, num_ctx=32768) == ContextWindow(
            32768, "num_ctx", None
        )

    def test_nothing_known_means_no_window(self) -> None:
        assert resolve_ollama_window(None) is None
        assert resolve_ollama_window(OllamaModelInfo(max_context=131072)) is None


class TestPlanFit:
    def test_an_unknown_window_changes_nothing(self) -> None:
        plan = plan_fit(None)

        assert plan.harness_profile is None
        assert plan.memory_token_budget is None
        assert plan.adjusted is False

    def test_a_roomy_window_changes_nothing(self) -> None:
        plan = plan_fit(200_000)

        assert plan.adjusted is False
        assert plan.harness_profile is None

    def test_a_roomy_window_keeps_the_requested_profile(self) -> None:
        assert (
            plan_fit(200_000, requested_profile=LEAN_PROFILE).harness_profile
            == LEAN_PROFILE
        )

    @pytest.mark.parametrize("window", [16_384, LEAN_WINDOW_MAX])
    def test_a_small_window_selects_lean_and_budgets_memory(self, window: int) -> None:
        plan = plan_fit(window)

        assert plan.harness_profile == LEAN_PROFILE
        assert plan.memory_token_budget == int(window * MEMORY_WINDOW_SHARE)
        assert plan.adjusted is True
        assert any("lean" in note for note in plan.notes)

    def test_the_window_just_above_the_threshold_keeps_the_full_harness(self) -> None:
        plan = plan_fit(LEAN_WINDOW_MAX + 1)

        assert plan.harness_profile is None
        assert plan.memory_token_budget is None

    @pytest.mark.parametrize(
        ("window", "budget"),
        [
            (8_192, 1_638),
            (16_384, 3_276),
            (32_768, 6_553),
            (65_536, 13_107),
            (99_999, 19_999),
        ],
    )
    def test_a_tool_result_may_take_a_fifth_of_the_window(
        self, window: int, budget: int
    ) -> None:
        plan = plan_fit(window)

        assert plan.tool_result_token_budget == budget
        assert any(
            f"{budget:,} tokens" in note and "saved to a file" in note
            for note in plan.notes
        )

    @pytest.mark.parametrize("window", [100_000, 128_000, 200_000, 1_000_000])
    def test_a_roomy_window_keeps_the_default_tool_result_limit(
        self, window: int
    ) -> None:
        plan = plan_fit(window)

        assert plan.tool_result_token_budget is None
        assert plan.adjusted is False

    def test_an_unknown_window_sets_no_tool_result_limit(self) -> None:
        assert plan_fit(None).tool_result_token_budget is None

    def test_the_default_matches_the_sdk(self) -> None:
        import inspect

        from bog_agents.middleware.filesystem import FilesystemMiddleware

        from bog_agents_cli.local_runtime import DEFAULT_TOOL_RESULT_TOKENS

        parameter = inspect.signature(FilesystemMiddleware.__init__).parameters[
            "tool_token_limit_before_evict"
        ]
        assert parameter.default == DEFAULT_TOOL_RESULT_TOKENS

    def test_an_explicit_profile_is_never_overridden(self) -> None:
        plan = plan_fit(16_384, requested_profile="custom")

        assert plan.harness_profile == "custom"
        assert plan.memory_token_budget == 4_096
        assert not any("lean" in note for note in plan.notes)

    def test_a_tiny_window_says_to_raise_num_ctx(self) -> None:
        plan = plan_fit(MIN_USABLE_WINDOW - 1)

        assert any("num_ctx" in note for note in plan.notes)
        assert not any("num_ctx" in note for note in plan_fit(MIN_USABLE_WINDOW).notes)


class TestModelWindow:
    def test_reads_max_input_tokens_from_the_profile(self) -> None:
        from types import SimpleNamespace

        from bog_agents_cli.local_runtime import model_window

        assert (
            model_window(SimpleNamespace(profile={"max_input_tokens": 16384})) == 16384
        )

    @pytest.mark.parametrize(
        "profile",
        [
            None,
            {},
            {"max_input_tokens": None},
            {"max_input_tokens": "16384"},
            {"max_input_tokens": True},
            {"max_input_tokens": 0},
        ],
    )
    def test_anything_else_is_unknown(self, profile: object) -> None:
        from types import SimpleNamespace

        from bog_agents_cli.local_runtime import model_window

        assert model_window(SimpleNamespace(profile=profile)) is None
        assert model_window(object()) is None

    def test_memory_budget_converts_to_characters(self) -> None:
        from bog_agents_cli.local_runtime import CHARS_PER_TOKEN

        assert plan_fit(16_384).memory_char_budget == 4_096 * CHARS_PER_TOKEN
        assert plan_fit(None).memory_char_budget is None
