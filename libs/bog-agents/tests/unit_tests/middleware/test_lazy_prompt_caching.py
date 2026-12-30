"""The prompt-caching slot must not load the Anthropic SDK for non-Anthropic sessions."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from bog_agents.middleware._prompt_caching import (
    AnthropicPromptCachingMiddleware,
    is_chat_anthropic,
    is_prompt_caching_middleware,
)


def _run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=180, check=False)


class TestImportCost:
    """Run in a fresh interpreter: this process has usually imported the package already."""

    def test_importing_the_graph_does_not_load_the_anthropic_sdk(self) -> None:
        result = _run(
            "import sys\n"
            "import bog_agents.graph\n"
            "import bog_agents.middleware.memory\n"
            "loaded = sorted(m for m in ('anthropic', 'langchain_anthropic') if m in sys.modules)\n"
            "print('LOADED', loaded)\n"
        )

        assert result.returncode == 0, result.stderr
        assert "LOADED []" in result.stdout

    def test_building_and_running_an_agent_on_another_model_does_not_load_it(self) -> None:
        result = _run(
            "import sys\n"
            "from langchain_core.language_models.fake_chat_models import FakeListChatModel\n"
            "from bog_agents import create_agent\n"
            "class _Model(FakeListChatModel):\n"
            "    def bind_tools(self, tools, **kwargs):\n"
            "        return self\n"
            "agent = create_agent(model=_Model(responses=['done']))\n"
            "out = agent.invoke({'messages': [('user', 'hi')]})\n"
            "print('REPLY', out['messages'][-1].content)\n"
            "print('LOADED', sorted(m for m in ('anthropic', 'langchain_anthropic') if m in sys.modules))\n"
        )

        assert result.returncode == 0, result.stderr
        assert "REPLY done" in result.stdout
        assert "LOADED []" in result.stdout


class TestStandIn:
    def test_it_keeps_the_upstream_class_name(self) -> None:
        assert AnthropicPromptCachingMiddleware.__name__ == "AnthropicPromptCachingMiddleware"
        assert AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore").name == "AnthropicPromptCachingMiddleware"

    def test_calls_pass_straight_through_while_the_package_is_not_loaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delitem(sys.modules, "langchain_anthropic", raising=False)
        middleware = AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore")
        request = SimpleNamespace(model=object())

        assert middleware.wrap_model_call(request, lambda req: ("handled", req)) == ("handled", request)  # type: ignore[arg-type]
        assert middleware._delegate is None
        assert "langchain_anthropic" not in sys.modules

    async def test_async_calls_pass_through_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delitem(sys.modules, "langchain_anthropic", raising=False)
        middleware = AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore")
        request = SimpleNamespace(model=object())

        async def _handler(req: Any) -> tuple[str, Any]:
            return "handled", req

        assert await middleware.awrap_model_call(request, _handler) == ("handled", request)  # type: ignore[arg-type]

    def test_it_forwards_to_the_upstream_middleware_once_the_package_is_loaded(self) -> None:
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware as Upstream

        middleware = AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore", ttl="1h")
        upstream = middleware._upstream()

        assert isinstance(upstream, Upstream)
        assert upstream.ttl == "1h"
        assert upstream.unsupported_model_behavior == "ignore"
        assert middleware._upstream() is upstream

    def test_a_non_anthropic_model_is_still_a_pass_through_after_loading(self) -> None:
        import langchain_anthropic  # noqa: F401 - the package being loaded is the precondition

        middleware = AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore")
        request = SimpleNamespace(model=object(), messages=[], system_message=None, tools=[], model_settings={})

        assert middleware.wrap_model_call(request, lambda req: ("handled", req)) == ("handled", request)  # type: ignore[arg-type]

    @pytest.mark.parametrize("behavior", ["warn", "raise"])
    def test_reporting_behaviours_create_the_upstream_middleware_immediately(self, behavior: str) -> None:
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware as Upstream

        middleware = AnthropicPromptCachingMiddleware(unsupported_model_behavior=behavior)

        assert isinstance(middleware._delegate, Upstream)

    def test_the_default_behaviour_is_upstreams_warn(self) -> None:
        assert AnthropicPromptCachingMiddleware()._delegate is not None


class TestTypeChecks:
    def test_is_chat_anthropic_recognises_a_real_instance(self) -> None:
        from langchain_anthropic import ChatAnthropic

        assert is_chat_anthropic(ChatAnthropic(model_name="claude-sonnet-4-6", api_key="test-key", timeout=5, stop=None)) is True  # type: ignore[arg-type]
        assert is_chat_anthropic(object()) is False

    def test_is_chat_anthropic_is_false_without_loading_the_package(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delitem(sys.modules, "langchain_anthropic", raising=False)

        assert is_chat_anthropic(object()) is False
        assert "langchain_anthropic" not in sys.modules

    def test_prompt_caching_slot_is_recognised_by_name(self) -> None:
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware as Upstream

        class _Subclass(Upstream):
            pass

        assert is_prompt_caching_middleware(Upstream(unsupported_model_behavior="ignore")) is True
        assert is_prompt_caching_middleware(AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore")) is True
        assert is_prompt_caching_middleware(_Subclass(unsupported_model_behavior="ignore")) is True
        assert is_prompt_caching_middleware(object()) is False


class TestEquivalenceOnAnAnthropicRequest:
    """On a real `ChatAnthropic` request the stand-in must do exactly what upstream does."""

    @staticmethod
    def _request() -> Any:
        from langchain.agents.middleware.types import ModelRequest
        from langchain_anthropic import ChatAnthropic
        from langchain_core.messages import HumanMessage, SystemMessage

        model = ChatAnthropic(model_name="claude-sonnet-4-6", api_key="test-key", timeout=5, stop=None)  # type: ignore[arg-type]
        return ModelRequest(
            model=model,
            messages=[HumanMessage(content="first"), HumanMessage(content="second")],
            system_message=SystemMessage(content="You are a careful assistant."),
            tools=[],
            state={"messages": []},  # type: ignore[arg-type]
            runtime=None,  # type: ignore[arg-type]
        )

    @staticmethod
    def _snapshot(request: Any) -> dict[str, Any]:
        system = request.system_message
        return {
            "model_settings": dict(request.model_settings),
            "system": getattr(system, "content", None),
            "messages": [message.content for message in request.messages],
        }

    def test_sync_requests_match_upstream(self) -> None:
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware as Upstream

        seen: dict[str, dict[str, Any]] = {}

        def _capture(label: str) -> Any:
            def _handler(request: Any) -> str:
                seen[label] = self._snapshot(request)
                return label

            return _handler

        Upstream(unsupported_model_behavior="ignore", ttl="1h").wrap_model_call(self._request(), _capture("upstream"))
        AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore", ttl="1h").wrap_model_call(self._request(), _capture("standin"))

        assert seen["standin"] == seen["upstream"]
        # Guard against a vacuous comparison: upstream really did mark the request.
        assert "cache_control" in str(seen["upstream"])

    async def test_async_requests_match_upstream(self) -> None:
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware as Upstream

        seen: dict[str, dict[str, Any]] = {}

        def _capture(label: str) -> Any:
            async def _handler(request: Any) -> str:
                seen[label] = self._snapshot(request)
                return label

            return _handler

        await Upstream(unsupported_model_behavior="ignore").awrap_model_call(self._request(), _capture("upstream"))
        await AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore").awrap_model_call(self._request(), _capture("standin"))

        assert seen["standin"] == seen["upstream"]
        assert "cache_control" in str(seen["upstream"])
